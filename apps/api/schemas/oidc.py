from typing import Literal

from pydantic import BaseModel, Field


class OidcStartRequest(BaseModel):
    purpose: Literal["login", "connect"]
    # From /auth/oidc/connect-code; only read to connect.
    email_code: str = Field("", max_length=16)


class OidcStartResponse(BaseModel):
    authorization_url: str
    ticket: str


class OidcCallback(BaseModel):
    code: str = Field(max_length=4096)
    state: str = Field(max_length=255)
    ticket: str = Field(max_length=4096)
