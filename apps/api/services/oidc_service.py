"""OpenID Connect sign-in: the authorization code flow with PKCE, against the one
provider in the environment.

What belongs to one attempt (state, nonce, PKCE verifier) travels in a signed
ticket the browser holds until the provider sends it back, so nothing is stored
here. Nobody is matched by email address: `redeem` returns issuer and subject,
and only an account connected to exactly that pair is signed in.
"""
import base64
import hashlib
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote_plus, urlencode, urljoin, urlsplit

import httpx
import jwt
from fastapi import HTTPException

from ..config import settings
from ..schemas.oidc import OidcCallback
from .auth_service import decode_token

logger = logging.getLogger(__name__)

Purpose = Literal["login", "connect"]

TICKET_TYPE = "oidc_ticket"
TICKET_MINUTES = 10
REQUEST_TIMEOUT_SECONDS = 5.0
CACHE_SECONDS = 300.0
CLOCK_SKEW_SECONDS = 60

# The provider signs with its private key. An HMAC algorithm would accept a token
# signed with something public, such as the published key itself.
SIGNING_ALGORITHMS = (
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512", "EdDSA",
)

UNAVAILABLE_DETAIL = "The sign-in provider is not answering right now. Try again in a moment."
EXPIRED_DETAIL = "This sign-in has expired or was cancelled. Please start again."
NOT_COMPLETED_DETAIL = (
    "The sign-in provider could not complete this sign-in. Please start again, "
    "and tell an admin if it keeps happening."
)
NOT_ACCEPTED_DETAIL = (
    "The sign-in provider did not accept the request. Single sign-on may not be "
    "set up correctly, so please tell an admin."
)
REFUSED_DETAIL = (
    "The sign-in provider's answer could not be accepted. Please start again, "
    "and tell an admin if it keeps happening."
)

# RFC 6749 section 5.2. Only these are logged: the rest of an error answer is
# free text that can repeat the code.
_TOKEN_ERRORS = frozenset({
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
    "unsupported_grant_type", "invalid_scope",
})

# What the provider can send back in place of a code: RFC 6749 section 4.1.2.1 and
# OpenID Connect Core section 3.1.2.6. It arrives through the browser, so nothing
# else is logged.
_AUTHORIZATION_ERRORS = frozenset({
    "invalid_request", "unauthorized_client", "access_denied", "unsupported_response_type",
    "invalid_scope", "server_error", "temporarily_unavailable", "interaction_required",
    "login_required", "account_selection_required", "consent_required", "invalid_request_uri",
    "invalid_request_object", "request_not_supported", "request_uri_not_supported",
    "registration_not_supported",
})

# Any other one means the request itself was wrong, so the setup is.
_ERROR_DETAILS = {
    "access_denied": EXPIRED_DETAIL,
    "server_error": NOT_COMPLETED_DETAIL,
    # Overloaded, or Keycloak's answer to someone who took too long.
    "temporarily_unavailable": NOT_COMPLETED_DETAIL,
}

_documents: dict[str, tuple[float, dict]] = {}


def _redirect_target(url: str, location: str) -> str:
    """Scheme, host and path, quoted for the log: a query can carry a code or token."""
    try:
        parts = urlsplit(urljoin(url, location))
        return repr(f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"[:300])
    except ValueError:
        return "an invalid address"


def _request(method: str, url: str, **kwargs) -> tuple[int, dict]:
    """Status and JSON object of an answer below 500; anything else is a 503."""
    try:
        response = httpx.request(
            method, url, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False, **kwargs
        )
        if response.has_redirect_location:
            # Not followed: a request can carry the code and the client secret.
            logger.error(
                "OIDC: %r redirects to %s (HTTP %s), and redirects are not followed; "
                "the provider has to answer at the first address",
                url, _redirect_target(url, response.headers["location"]), response.status_code,
            )
            raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
        body = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as exc:
        logger.error("OIDC: no usable answer from %r (%s)", url, type(exc).__name__)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from None
    if response.status_code >= 500 or not isinstance(body, dict):
        logger.error("OIDC: no usable answer from %r (HTTP %s)", url, response.status_code)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    return response.status_code, body


def _document(url: str, *, fresh: bool = False) -> dict:
    cached = _documents.get(url)
    if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    status, body = _request("GET", url)
    if status != 200:
        logger.error("OIDC: %r answered HTTP %s", url, status)
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    _documents[url] = (time.monotonic(), body)
    return body


def _provider() -> dict:
    url = settings.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
    document = _document(url)
    missing = [
        key for key in ("authorization_endpoint", "token_endpoint", "jwks_uri")
        if not isinstance(document.get(key), str)
    ]
    if document.get("issuer") != settings.oidc_issuer or missing:
        logger.error(
            "OIDC: %r names the issuer %r and OIDC_ISSUER is %r (they must be identical, "
            "trailing slash included); missing: %s",
            url, document.get("issuer"), settings.oidc_issuer, missing or "nothing",
        )
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL)
    return document


def _redirect_uri() -> str:
    # From the configuration, never from the Host header, which the caller picks.
    return settings.frontend_url.strip().rstrip("/") + "/login/oidc"


def start(purpose: Purpose, user_id: uuid.UUID | None = None) -> tuple[str, str]:
    """The provider's sign-in URL and the ticket that `redeem` wants back."""
    endpoint = _provider()["authorization_endpoint"]
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    query = urlencode({
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": _redirect_uri(),
        "scope": "openid",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge.rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        # On a shared browser the provider may still have someone else signed in,
        # and would connect their login without asking.
        **({"prompt": "login"} if purpose == "connect" else {}),
    })
    ticket = jwt.encode(
        {
            "type": TICKET_TYPE,
            "purpose": purpose,
            "user_id": str(user_id) if user_id else None,
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=TICKET_MINUTES),
        },
        settings.jwt_secret, algorithm=settings.jwt_algorithm,
    )
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", ticket


def redeem(
    callback: OidcCallback, purpose: Purpose, user_id: uuid.UUID | None = None
) -> tuple[str, str]:
    """Trade the provider's code for the verified (issuer, subject) behind it."""
    attempt = decode_token(callback.ticket)
    if (
        not attempt
        or attempt.get("type") != TICKET_TYPE
        or attempt["purpose"] != purpose
        or attempt["user_id"] != (str(user_id) if user_id else None)
        or attempt["state"] != callback.state
    ):
        raise HTTPException(status_code=400, detail=EXPIRED_DETAIL)
    if not callback.code:
        logger.warning(
            "OIDC: the provider sent someone back without a code (%s)",
            callback.error if callback.error in _AUTHORIZATION_ERRORS else "no standard error code",
        )
        raise HTTPException(
            status_code=400, detail=_ERROR_DETAILS.get(callback.error, NOT_ACCEPTED_DETAIL)
        )
    provider = _provider()
    id_token = _exchange_code(provider, callback.code, attempt["verifier"])
    try:
        claims = _verified_claims(provider, id_token, attempt["nonce"])
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("OIDC: refused an id_token (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail=REFUSED_DETAIL) from None
    return claims["iss"], claims["sub"]


def _exchange_code(provider: dict, code: str, verifier: str) -> str:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _redirect_uri(),
        "code_verifier": verifier,
    }
    auth = None
    # client_secret_basic is what a provider supports unless it says otherwise.
    methods = provider.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if settings.oidc_client_secret and "client_secret_basic" in methods:
        auth = (quote_plus(settings.oidc_client_id), quote_plus(settings.oidc_client_secret))
    else:
        form["client_id"] = settings.oidc_client_id
        if settings.oidc_client_secret:
            form["client_secret"] = settings.oidc_client_secret
    status, body = _request("POST", provider["token_endpoint"], data=form, auth=auth)
    if status == 200 and isinstance(body.get("id_token"), str):
        return body["id_token"]
    error = body.get("error")
    known = isinstance(error, str) and error in _TOKEN_ERRORS
    logger.warning(
        "OIDC: the token endpoint answered HTTP %s without an id_token (%s)",
        status, error if known else "no standard error code",
    )
    detail = EXPIRED_DETAIL if error == "invalid_grant" else REFUSED_DETAIL
    raise HTTPException(status_code=400, detail=detail)


def _verified_claims(provider: dict, id_token: str, nonce: str) -> dict:
    try:
        claims = _decode(provider, id_token, fresh_keys=False)
    except jwt.InvalidSignatureError:
        # The provider may have changed its keys since they were cached.
        claims = _decode(provider, id_token, fresh_keys=True)
    if claims["nonce"] != nonce:
        raise jwt.InvalidTokenError("nonce")
    authorized_party = claims.get("azp")
    if authorized_party is None and isinstance(claims["aud"], list) and len(claims["aud"]) > 1:
        raise jwt.MissingRequiredClaimError("azp")
    if authorized_party not in (None, settings.oidc_client_id):
        raise jwt.InvalidAudienceError("azp")
    # 255 is the specification's limit, and the column's.
    if not 0 < len(claims["sub"]) <= 255:
        raise jwt.InvalidTokenError("sub")
    return claims


def _decode(provider: dict, id_token: str, *, fresh_keys: bool) -> dict:
    header = jwt.get_unverified_header(id_token)
    algorithm = header.get("alg")
    if algorithm not in SIGNING_ALGORITHMS:
        raise jwt.InvalidAlgorithmError("alg")
    keys = [
        key for key in _document(provider["jwks_uri"], fresh=fresh_keys).get("keys", [])
        if key.get("use", "sig") == "sig"
        and key.get("alg", algorithm) == algorithm
        and ("kid" not in header or key.get("kid") == header["kid"])
    ]
    # Without a kid the key has to be the only candidate.
    if len(keys) != 1:
        raise jwt.InvalidSignatureError("no matching key")
    return jwt.decode(
        id_token,
        jwt.PyJWK(keys[0], algorithm=algorithm),
        algorithms=[algorithm],
        audience=settings.oidc_client_id,
        issuer=settings.oidc_issuer,
        leeway=CLOCK_SKEW_SECONDS,
        options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
    )
