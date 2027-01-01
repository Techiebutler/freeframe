"""Sign-in through the instance's OpenID Connect provider (off unless configured)."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..middleware.auth import get_current_user, get_optional_user
from ..middleware.rate_limit import enforce_rate_limit, rate_limit
from ..models.user import User, UserStatus
from ..schemas.auth import TokenResponse
from ..schemas.oidc import OidcCallback, OidcStartRequest, OidcStartResponse
from ..services import oidc_service
from ..services.auth_service import get_user_by_id
from ..services.redis_service import generate_magic_code, store_magic_code, verify_magic_code
from ..services.session_cookies import require_same_origin_for_web
from ..tasks.celery_app import send_task_safe
from ..tasks.email_tasks import send_oidc_connect_code_email, send_oidc_connected_email
from .auth import (
    INVITE_NOT_ACCEPTED_DETAIL, MAGIC_CODE_EXPIRY_MINUTES, MAGIC_CODE_FAILURE_DETAIL, _issue_tokens,
)

# Coded, because the web app answers it with the way to connect, not as an error.
NOT_CONNECTED_DETAIL = {
    "code": "oidc_not_connected",
    "message": "Sign in once with your password or a code, then click Connect in your profile.",
}


def _require_configured() -> None:
    if not settings.oidc_enabled:
        raise HTTPException(status_code=404, detail="Single sign-on is not set up on this server.")


def _connect_code_key(user: User) -> str:
    """Apart from the sign-in code, which is kept under the bare user id: neither
    works as the other, and wrong guesses at one do not use up the other's."""
    return f"oidc_connect:{user.id}"


# Per account, not per address: a whole office may connect on the same morning,
# and a stolen session could guess from many addresses.
def _limit_account(user: User, action: str, max_requests: int) -> None:
    enforce_rate_limit(str(user.id), action, max_requests, 600)


router = APIRouter(prefix="/auth/oidc", tags=["auth"], dependencies=[Depends(_require_configured)])


# A failed sign-in is never a 401 here: the web app takes that as a lapsed
# session, refreshes, and sends the request again with a code that only works
# once. A 401 means the caller's own session is over.


@router.post("/connect-code", status_code=status.HTTP_204_NO_CONTENT)
def send_connect_code(current_user: User = Depends(get_current_user)):
    """Mail the signed-in account the code that `/start` wants before connecting."""
    _limit_account(current_user, "oidc_connect_code", 5)
    code = generate_magic_code()
    store_magic_code(_connect_code_key(current_user), code)
    send_task_safe(send_oidc_connect_code_email, current_user.email, code, MAGIC_CODE_EXPIRY_MINUTES)


@router.post("/start", response_model=OidcStartResponse, dependencies=[Depends(rate_limit("oidc_start", 30, 60))])
def start(body: OidcStartRequest, current_user: User | None = Depends(get_optional_user)):
    """Anyone, to sign in; signed-in users with the code mailed to them, to connect.

    A connected login opens the account for good, so a session alone, which may
    be a stolen one, does not get a connect ticket.
    """
    if body.purpose == "login":
        url, ticket = oidc_service.start("login")
    elif current_user:
        _limit_account(current_user, "oidc_connect_start", 10)
        # Before the code, which works once, so that a provider that is down
        # does not use it up.
        url, ticket = oidc_service.start("connect", current_user.id)
        proven, _ = verify_magic_code(_connect_code_key(current_user), body.email_code)
        if not proven:
            raise HTTPException(status_code=400, detail=MAGIC_CODE_FAILURE_DETAIL)
    else:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return OidcStartResponse(authorization_url=url, ticket=ticket)


@router.post("/login", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(require_same_origin_for_web), Depends(rate_limit("oidc_login", 30, 60))])
def login(body: OidcCallback, request: Request, response: Response, db: Session = Depends(get_db)):
    """Sign in the account connected to this login. Never creates or connects one."""
    issuer, subject = oidc_service.redeem(body.ticket, body.state, body.code, "login")
    user = db.query(User).filter(
        User.oidc_issuer == issuer,
        User.oidc_subject == subject,
        User.deleted_at.is_(None),
    ).first()
    if not user:
        raise HTTPException(status_code=403, detail=NOT_CONNECTED_DETAIL)
    if user.status == UserStatus.deactivated:
        raise HTTPException(status_code=403, detail="This account is deactivated. Please contact an admin.")
    # The same rule as verify_magic_code: a pending account whose email is
    # verified is a working one that an earlier release let in by code.
    if user.status == UserStatus.pending_invite and not user.email_verified:
        raise HTTPException(status_code=403, detail=INVITE_NOT_ACCEPTED_DETAIL)
    return _issue_tokens(request, response, user)


@router.post("/connect", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(rate_limit("oidc_connect", 30, 60))])
def connect(body: OidcCallback, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Connect the signed-in account to this login."""
    user_id = current_user.id
    # Hands the connection back to the pool while the provider takes its time.
    db.rollback()
    identity = oidc_service.redeem(body.ticket, body.state, body.code, "connect", user_id)
    # Read again: the account may have been deleted or deactivated meanwhile.
    user = get_user_by_id(db, user_id)
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=401, detail="User not found or deactivated")
    if user.oidc_connected:
        if identity == (user.oidc_issuer, user.oidc_subject):
            return
        raise HTTPException(status_code=409, detail="Your account is already connected to another login. Disconnect that one first.")
    user.oidc_issuer, user.oidc_subject = identity
    email = user.email
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This login is already connected to another account.") from None
    try:
        send_task_safe(send_oidc_connected_email, email)
    except Exception:
        pass  # the login is connected either way


@router.post("/disconnect", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Forget the login the signed-in account is connected to."""
    current_user.oidc_issuer = None
    current_user.oidc_subject = None
    db.commit()
