"""Auth-facing models. Nothing here may echo a secret back, so no field is ever a password."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import EMAIL_MAX_LEN, EMAIL_PATTERN, ID_PATTERN, UUID_PATTERN


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class LoginRequest(Strict):
    identifier: str = Field(min_length=3, max_length=160)
    password: str = Field(min_length=1, max_length=256)
    totp: str | None = Field(default=None, pattern=r"^\d{6}$")
    recovery: str | None = Field(default=None, min_length=6, max_length=16)
    org: str | None = Field(default=None, pattern=UUID_PATTERN)

    @model_validator(mode="before")
    @classmethod
    def _coerce_email(cls, data: Any) -> Any:
        if isinstance(data, dict) and "email" in data and "identifier" not in data:
            out = dict(data)
            out["identifier"] = out.pop("email")
            return out
        return data


class RefreshRequest(Strict):
    org: str | None = Field(default=None, pattern=UUID_PATTERN)


class RequestAccessRequest(Strict):
    """Self-serve *request* for access. Grants nothing on its own (owner decision)."""

    email: str = Field(pattern=EMAIL_PATTERN, max_length=EMAIL_MAX_LEN)
    org_name: str = Field(min_length=2, max_length=120)
    display_name: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=12, max_length=256)
    note: str = Field(default="", max_length=400)


class VerifyEmailRequest(Strict):
    token: str = Field(min_length=16, max_length=256)


class PasswordResetRequest(Strict):
    """One shape for both "send the link" and "use the link" so neither reveals which happened."""

    email: str | None = Field(default=None, pattern=EMAIL_PATTERN, max_length=EMAIL_MAX_LEN)
    token: str | None = Field(default=None, min_length=16, max_length=256)
    new_password: str | None = Field(default=None, min_length=12, max_length=256)


class TotpEnrollRequest(Strict):
    password: str = Field(min_length=1, max_length=256)


class TotpVerifyRequest(Strict):
    code: str = Field(pattern=r"^\d{6}$")
    recovery: str | None = Field(default=None, min_length=6, max_length=16)


class PasswordChangeRequest(Strict):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=12, max_length=256)


class SessionOut(Strict):
    jti: str = Field(pattern=ID_PATTERN)
    kind: Literal["user", "impersonation", "refresh"]
    org8: str | None = None
    role: str | None = None
    issued_at: int
    expires_at: int
    current: bool = False
    parent_jti: str | None = None


class MeOut(Strict):
    user_id: str
    email: str
    display_name: str
    status: str
    control_role: str | None
    org8: str | None
    active_org_id: str | None = None
    org_name: str | None
    role: str | None
    mfa: bool
    mfa_pending: bool
    memberships: list[dict[str, str]]
    csrf_hint_length: int = 22


class LoginOut(Strict):
    authenticated: bool = True
    user: dict[str, object]
    orgs: list[dict[str, str]]
    csrf: str = Field(description="Mirror of the CSRF cookie value; header must repeat it.")
    expires_at: int
    mfa_required: bool = False


class RequestAccessOut(Strict):
    """Deliberately word-for-word identical whether or not the email already exists."""

    received: bool = True
    state: Literal["pending"] = "pending"
    message: str = "Request received. An administrator reviews new organisations before anything is provisioned."


class GenericAck(Strict):
    ok: bool = True
    message: str
