import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def _validate_password_complexity(value: str) -> str:
    """L-4 fix: the API previously enforced length only (8-128 chars) — the
    upper/lower/digit rule shown to users was client-side JS only (see
    main.py's reset-password page), so a direct API call could set
    "aaaaaaaa" as a password. Mirrors that same rule server-side."""
    if not re.search(r"[A-Z]", value):
        raise ValueError("Password must contain at least one uppercase letter")
    if not re.search(r"[a-z]", value):
        raise ValueError("Password must contain at least one lowercase letter")
    if not re.search(r"[0-9]", value):
        raise ValueError("Password must contain at least one number")
    return value


class AuthUserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    first_name: str
    last_name: str
    is_active: bool
    is_verified: bool
    # True when the account is linked to a Sign in with Apple identity; the
    # app uses it to ask for Apple re-confirmation before account deletion.
    apple_linked: bool = False


class DeleteAccountRequest(BaseModel):
    """Explicit confirmation for irreversible account deletion. The client
    must send the literal string "DELETE" so a stray/replayed request with
    an empty body can never wipe an account."""

    confirmation: Literal["DELETE"]
    # Sign in with Apple accounts: a fresh one-time authorization code from
    # re-confirming with Apple, so the server can revoke the user's Apple
    # tokens (App Store 5.1.1(v)). Optional so deletion still works where
    # Apple sign-in isn't available (e.g. the same account on Android).
    apple_authorization_code: str | None = Field(default=None, min_length=10, max_length=4096)


class UpdateProfileRequest(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=120)
    last_name: str | None = Field(default=None, min_length=1, max_length=120)


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    first_name: str = Field(min_length=1, max_length=120)
    last_name: str = Field(min_length=1, max_length=120)
    device_name: str | None = Field(default=None, max_length=120)
    platform: str | None = Field(default=None, max_length=40)

    _validate_password = field_validator("password")(_validate_password_complexity)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    device_name: str | None = Field(default=None, max_length=120)
    platform: str | None = Field(default=None, max_length=40)


class SocialLoginRequest(BaseModel):
    provider: Literal["google", "apple"]
    id_token: str = Field(min_length=20)
    email: EmailStr | None = None
    first_name: str | None = Field(default=None, max_length=120)
    last_name: str | None = Field(default=None, max_length=120)
    device_name: str | None = Field(default=None, max_length=120)
    platform: str | None = Field(default=None, max_length=40)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20)


class LogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=20)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=20)
    new_password: str = Field(min_length=8, max_length=128)

    _validate_new_password = field_validator("new_password")(_validate_password_complexity)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=20)


class AuthResponse(BaseModel):
    user: AuthUserOut
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    access_token_expires_in: int


class MessageResponse(BaseModel):
    message: str
