from pydantic import AfterValidator, BaseModel, EmailStr, model_validator, Field
from typing import Annotated, Literal
import string
import uuid
from ..models.user import UserStatus
from ..services.auth_service import BCRYPT_MAX_PASSWORD_BYTES
from ..services.avatar_keys import sign_avatar


def _reject_bcrypt_overflow(v: str) -> str:
    """Reject passwords bcrypt would silently truncate.

    The limit is 72 *bytes*, but Field(max_length=...) counts characters, so a
    72-character password of multi-byte characters still overflows: bcrypt
    hashes only its first 72 bytes and any two passwords sharing that prefix
    verify against the same hash. Measure the encoded length instead.
    """
    if len(v.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(
            f"password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes when UTF-8 encoded"
        )
    return v


# Password constraints for anything that *sets* a password. The 8-char floor
# closes the empty/1-char password hole that let accounts be created with
# trivially-guessable credentials; the byte ceiling stops a new password from
# ever being stored truncated.
NewPassword = Annotated[str, Field(min_length=8), AfterValidator(_reject_bcrypt_overflow)]


def _require_non_blank_name(v: str) -> str:
    """Trim a display name and reject one that is only whitespace.

    `min_length=1` alone counts characters, so "   " satisfies it and then
    strips to the empty string — which `User.name` accepts, being
    `String(255), nullable=False`, and which renders as a blank author on every
    comment. Trimming here rather than at the call site means every consumer of
    the field gets the stored form, and there is one place to look for the rule.
    """
    trimmed = v.strip()
    if not trimmed:
        raise ValueError("name must not be blank")
    return trimmed


# A user-visible display name. Bounded to match `User.name` (String(255)); the
# bound is applied before trimming, so the stored value is always within it.
DisplayName = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_require_non_blank_name)]

# A `#rrggbb` colour, stored lowercase so the same colour is always the same
# string. Six digits only: `User.avatar_color` is String(7), and the frontend
# colour input emits nothing else.
HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$"), AfterValidator(str.lower)]

# The address a new user is stored under: lowercase, so new accounts never
# differ only by case. Sign-in schemas keep plain EmailStr on purpose, since
# get_user_by_email needs the address as typed to reach a legacy mixed-case row.
# ASCII only: the checks fold with Postgres lower(), which str.lower() disagrees
# with on some non-ASCII letters (İ), so non-ASCII is left as typed.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
NewUserEmail = Annotated[EmailStr, AfterValidator(lambda v: v.strip().translate(_ASCII_LOWER))]

class LoginRequest(BaseModel):
    email: EmailStr
    # No length bounds on login. A creation-side floor prevents new weak
    # passwords, but enforcing bounds here would lock out existing accounts
    # (422 instead of 401) — both ones set before the floor existed and ones
    # longer than the bcrypt ceiling, which still authenticate correctly
    # because verification truncates to the same 72 bytes the hash was made
    # from. The cap below is only a sanity bound so an oversized body never
    # reaches the hashing path.
    password: str = Field(max_length=4096)

class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str = "bearer"
    needs_password: bool = False  # True if user needs to set password

class RefreshRequest(BaseModel):
    refresh_token: str

class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    name: str
    avatar_url: str | None
    avatar_color: str | None = None
    status: UserStatus
    email_verified: bool = False
    is_superadmin: bool = False
    oidc_connected: bool = False
    preferences: dict = {}

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def resolve_avatar_url(self) -> "UserResponse":
        # The column holds a storage key. Only this user's own uploaded avatar
        # is signed; any other value (another prefix, another user's key, a
        # full URL) is shown as no avatar rather than handed out as a link.
        self.avatar_url = sign_avatar(self.id, self.avatar_url)
        return self

class AdminUserResponse(UserResponse):
    """UserResponse plus the pending invite token.

    Only for admin-gated endpoints: exposing invite_token to any authenticated
    caller lets them hijack a pending invite before the invitee accepts it.
    """
    invite_token: str | None = None

class InviteRequest(BaseModel):
    email: NewUserEmail
    # Unbounded, a long pasted name reached the INSERT as a DataError and a 500.
    name: DisplayName

# Magic code flow
class SendMagicCodeRequest(BaseModel):
    email: EmailStr
    # As in VerifyMagicCodeRequest: asks for the code that connects.
    oidc_ticket: str | None = Field(None, max_length=8192)

class SendMagicCodeResponse(BaseModel):
    message: str
    email: str

class VerifyMagicCodeRequest(BaseModel):
    email: EmailStr
    code: str
    # From a single sign-on that found no account: connects it to this one.
    oidc_ticket: str | None = Field(None, max_length=8192)

class SetPasswordRequest(BaseModel):
    password: NewPassword

# Invite flow
class AcceptInviteRequest(BaseModel):
    token: str
    password: NewPassword
    # The accept screen has always asked for this, validated it and sent it;
    # the model did not declare it, so pydantic's default extra="ignore"
    # dropped it and the invitee kept the name derived from their email
    # address. Required rather than optional: the only caller already sends it,
    # and a silently-ignored field is the bug being fixed here.
    name: DisplayName

class InviteInfoResponse(BaseModel):
    email: str
    name: str
    org_name: str | None = None

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: NewPassword

class UpdateProfileRequest(BaseModel):
    # Same rule as the accept-invite screen: this writes `User.name`, and a name
    # that trims to empty renders as a blank author everywhere it is shown.
    # Optional because this is a PATCH; a body that omits it leaves it alone.
    name: DisplayName | None = None
    # No `avatar_url`. It holds a storage key that every response signs, so it
    # is only ever set by the avatar upload confirm step, which checks the key
    # is under the caller's own prefix. A client that still sends it gets the
    # usual extra-field treatment: ignored.
    #
    # Unlike `name`, an explicit null is meaningful (back to the default
    # colour), so the router checks `model_fields_set` rather than `is None`.
    avatar_color: HexColor | None = None

class UpdateUserRoleRequest(BaseModel):
    is_admin: bool

class DeactivateUserRequest(BaseModel):
    user_id: uuid.UUID


# Notification preferences are a flat map of short strings — the settings UI
# writes one choice per channel (e.g. {"mentions": "all_on"}). Bounding the key
# count and the key/value lengths is what actually makes "primitive values
# only" true: a bare `dict` accepted arbitrarily deep and arbitrarily large
# JSON, which is the stored-value surface this schema exists to close.
_PreferenceString = Annotated[str, Field(max_length=64)]
NotificationPreferences = Annotated[
    dict[_PreferenceString, _PreferenceString], Field(max_length=50)
]


class ProjectsViewPreferences(BaseModel):
    """Projects page appearance: grid or list, the grid's card size, whether
    grid cards show their info row, and the sort order."""
    model_config = {"extra": "forbid"}

    layout: Literal["grid", "list"]
    card_size: Literal["S", "M", "L"]
    show_card_info: bool = True
    sort_key: Literal["date", "name"] = "date"
    sort_direction: Literal["asc", "desc"] = "desc"


class PreferencesUpdate(BaseModel):
    """Schema-constrained preferences update.

    Replaces the previous `body: dict` signature on PATCH /auth/me/preferences
    so users can't store arbitrary giant/nested values (which would also be a
    stored-XSS surface if any preference is rendered back without escaping).
    Known keys only, primitive values only.
    """
    # Reject unknown keys instead of dropping them. Pydantic's default is to
    # ignore extras, which would answer 200 OK for a preference this schema
    # doesn't model while silently discarding the write.
    model_config = {"extra": "forbid"}

    theme: _PreferenceString | None = None
    notifications: NotificationPreferences | None = None
    projects_view: ProjectsViewPreferences | None = None

