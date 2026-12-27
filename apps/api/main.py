import logging
import math
import os
import re
import signal
import threading
from contextlib import asynccontextmanager, contextmanager
import redis
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from .config import settings
from .routers import auth, oidc, users, projects, upload, events, assets, me, comments, approvals, share, share_verdicts, metadata, branding, instance_branding, notifications, admin, setup, folders, hls_proxy, instance_settings, thumbnails
from .services.event_service import allow_streams, end_streams
from .services.s3_service import run_startup_bucket_setup
from .services.email_service import mail_is_configured
from .middleware.global_rate_limit import GlobalRateLimitMiddleware
from .middleware.setup_guard import SetupGuardMiddleware


# Paths whose next segment is a credential: an invite token sets the account's
# password, and a share token opens the link.
_TOKEN_IN_PATH = re.compile(r"^(/auth/invite/|/share/)[^/]+")


class _DropQueryStringFilter(logging.Filter):
    """Keep credentials out of the access log. Some URLs carry them in the query
    string, because the client cannot send a header there: `?token=` on /hls
    (hls.js segment fetches) and /events (EventSource), `?share_session=` on the
    share routes. Others carry one in the path (`_TOKEN_IN_PATH`), which is
    replaced with `<redacted>`. uvicorn logs the path with its query as the
    third argument."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = _TOKEN_IN_PATH.sub(r"\1<redacted>", args[2].split("?", 1)[0])
            record.args = args[:2] + (path,) + args[3:]
        return True


# On the logger rather than a handler: gunicorn's UvicornWorker replaces this
# logger's handlers with its own (--access-logfile) but leaves its filters alone.
logging.getLogger("uvicorn.access").addFilter(_DropQueryStringFilter())

@contextmanager
def _end_streams_on_stop():
    """End the open event streams when the server is told to stop.

    uvicorn closes its sockets on SIGTERM and then waits for open responses, and
    runs the lifespan's own shutdown only after that, which an event stream holds
    up for good. So this listens for the signal itself and passes it on. It does
    nothing where there is no handler to pass it on to, or off the main thread
    (the test client), where signals cannot be set."""
    allow_streams()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {
            sig: handler
            for sig in (signal.SIGTERM, signal.SIGINT)
            if callable(handler := signal.getsignal(sig))
        }

    def stop(sig, frame):
        try:
            end_streams()
        finally:  # whatever happens above, the server still has to hear the signal
            previous[sig](sig, frame)

    for sig in previous:
        signal.signal(sig, stop)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            if signal.getsignal(sig) is stop:
                signal.signal(sig, handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Run bucket setup off the request path (daemon thread) so a slow or unreachable
    # object store can't block app startup (deploy-test finding #6).
    threading.Thread(target=run_startup_bucket_setup, name="s3-bucket-setup", daemon=True).start()
    if not mail_is_configured():
        logging.getLogger("apps.api.startup").warning(
            "Email is not configured (MAIL_PROVIDER=%s) — magic-code login and invites "
            "will FAIL until you configure SMTP or SES. See docs/deployment.md.",
            settings.mail_provider,
        )
    if settings.cors_allows_any_origin:
        logging.getLogger("apps.api.startup").warning(
            "CORS_ALLOW_ORIGINS=* allows credentialed requests from any origin. "
            "Use an explicit allowlist, especially with browser refresh cookies enabled."
        )
    with _end_streams_on_stop():
        yield

_disable_docs = os.getenv("DISABLE_DOCS", "").lower() in ("true", "1", "yes")

app = FastAPI(
    title="FreeFrame API",
    description="Media review platform API",
    version="1.0.0",
    lifespan=lifespan,
    contact={"name": "FreeFrame", "url": "https://github.com/Techiebutler/freeframe"},
    license_info={"name": "MIT"},
    docs_url=None if _disable_docs else "/docs",
    redoc_url=None if _disable_docs else "/redoc",
    openapi_url=None if _disable_docs else "/openapi.json",
)

# Surface an obvious warning when the interactive API docs + OpenAPI schema
# are exposed on a production frontend. The schema enumerates every endpoint
# and Pydantic field on the app, which is a significant attack-surface leak
# when FRONTEND_URL is a public hostname. The /docs,/redoc,/openapi.json
# endpoints should be disabled in production via DISABLE_DOCS=true.
if not _disable_docs:
    from urllib.parse import urlparse
    _fu = (settings.frontend_url or "").strip()
    _fh = (urlparse(_fu).hostname or "").lower()
    if _fh and _fh not in ("localhost", "127.0.0.1", "0.0.0.0"):
        logging.getLogger("apps.api.startup").warning(
            "FastAPI docs and OpenAPI schema are ENABLED at /docs, /redoc, "
            "/openapi.json with FRONTEND_URL=%r (non-localhost). Set "
            "DISABLE_DOCS=true in production to suppress this exposure.",
            _fu,
        )

if settings.cors_allows_any_origin:
    # Allow any origin. A literal "*" can't be combined with allow_credentials,
    # so echo the request origin via regex instead (keeps credentialed requests working).
    _cors_origin_kwargs = {"allow_origin_regex": ".*"}
else:
    _cors_origin_kwargs = {"allow_origins": settings.cors_origins}

# Routes whose whole body is a password check: a body that is not an object at
# all (a bare string) fails at loc ("body",) and would be echoed back whole.
_PASSWORD_BODY_ROUTES = frozenset({"/share/{token}/verify"})


def _names_a_password(loc) -> bool:
    return any(isinstance(part, str) and "password" in part.lower() for part in loc)


def _is_credential_body(loc, route_path: str) -> bool:
    if route_path.startswith("/auth/oidc/"):
        return True  # every field is one: the code, the state and the ticket
    return loc == ("body",) and route_path in _PASSWORD_BODY_ROUTES


def _without_password_input(request: Request, errors: list) -> list:
    """FastAPI's 422 detail echoes each failing value as `input`. Drop it (and
    `ctx`, which can repeat it) for errors about a password field, and for a
    non-object body on a password route, and for everything on the OpenID Connect
    routes, so a credential is never sent back in an error. Every other error is
    passed through untouched."""
    route = request.scope.get("route")
    route_path = getattr(route, "path", "")
    cleaned = []
    for error in errors:
        loc = tuple(error.get("loc", ()))
        if _names_a_password(loc) or _is_credential_body(loc, route_path):
            error = {k: v for k, v in error.items() if k not in ("input", "ctx")}
        cleaned.append(error)
    return cleaned


def _json_safe(value, depth: int = 80):
    """`value` as a JSON response can hold it. An error echoes what was sent:
    `1e999` parses to infinity, which is not JSON, so it is spelled as text, and
    what is nested past `depth` would end in a RecursionError, so it is cut."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (dict, list)) and depth == 0:
        return "..."
    if isinstance(value, dict):
        return {k: _json_safe(v, depth - 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v, depth - 1) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def _request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # The same response as FastAPI's default handler, minus echoed passwords.
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_json_safe(_without_password_input(request, exc.errors())))},
    )


@app.exception_handler(redis.exceptions.ConnectionError)
@app.exception_handler(redis.exceptions.TimeoutError)
async def redis_unavailable(request: Request, exc: redis.exceptions.RedisError):
    """What needs Redis and cannot go on without it, such as a sign-in code. The
    rate limiters never get here: they let the request through."""
    logging.getLogger("apps.api.redis").error("Redis is not available: %s: %s", type(exc).__name__, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is not answering right now. Try again in a moment."},
        headers={"Retry-After": "5"},
    )


app.add_middleware(GlobalRateLimitMiddleware)
app.add_middleware(SetupGuardMiddleware)
# add_middleware prepends, so the one added last runs first. CORS has to be
# outermost: the limiter's 429 and the setup guard's 503 are returned without
# reaching anything inside them, and without CORS headers the browser hides
# the status (and Retry-After) behind a network error (#525). It also answers
# preflights before they count against the read limit.
app.add_middleware(
    CORSMiddleware,
    **_cors_origin_kwargs,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Retry-After"],
)

app.include_router(auth.router)
app.include_router(oidc.router)
app.include_router(users.router)
app.include_router(projects.router)
app.include_router(upload.router)
app.include_router(events.router)
app.include_router(assets.router)
app.include_router(me.router)
app.include_router(comments.router)
app.include_router(approvals.router)
app.include_router(share.router)
app.include_router(share_verdicts.router)
app.include_router(metadata.router)
app.include_router(branding.router)
app.include_router(notifications.router)
app.include_router(admin.router)
app.include_router(setup.router)
app.include_router(folders.router)
app.include_router(hls_proxy.router)
app.include_router(instance_settings.router)
app.include_router(instance_branding.router)
app.include_router(thumbnails.router)

# async, so that it needs none of the threads that busy routes share.
@app.get("/health")
async def health():
    return {"status": "ok"}

