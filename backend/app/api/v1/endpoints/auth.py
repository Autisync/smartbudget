import jwt
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.deps import current_user, db_session
from app.core import errors
from app.core.redis import get_redis
from app.core.security import decode_token
from app.schemas.auth import (
    AuthResponse,
    AuthUserOut,
    DeleteAccountRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    MessageResponse,
    RefreshRequest,
    ResetPasswordRequest,
    SignupRequest,
    SocialLoginRequest,
    UpdateProfileRequest,
    VerifyEmailRequest,
)
from app.services.auth_service import AuthService
from app.services.rate_limiter import RateLimiterService

router = APIRouter()


def limiter() -> RateLimiterService:
    return RateLimiterService(get_redis())


@router.post("/signup", response_model=AuthResponse)
def signup(payload: SignupRequest, request: Request, db: Session = Depends(db_session)):
    ip_key = request.client.host if request.client else None
    service = AuthService(db)
    return service.signup(
        email=payload.email,
        password=payload.password,
        first_name=payload.first_name,
        last_name=payload.last_name,
        device_name=payload.device_name,
        platform=payload.platform,
        request_ip=ip_key,
    )


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    request: Request,
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    ip_key = request.client.host if request.client else "unknown"
    if not rate_limiter.check_login_attempts(f"{ip_key}:{payload.email.lower()}"):
        raise errors.bad_request("Too many login attempts. Try again later.")
    # M-1: also enforce an IP-independent, per-account cap so rotating source
    # IPs can't bypass the per-(IP, email) bucket above.
    if not rate_limiter.check_login_attempts_per_account(payload.email):
        raise errors.bad_request("Too many login attempts. Try again later.")

    service = AuthService(db)
    return service.login(
        email=payload.email,
        password=payload.password,
        device_name=payload.device_name,
        platform=payload.platform,
        request_ip=ip_key,
    )


@router.post("/social-login", response_model=AuthResponse)
def social_login(
    payload: SocialLoginRequest,
    request: Request,
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    ip_key = request.client.host if request.client else "unknown"
    email_key = payload.email.lower() if payload.email else "unknown"
    if not rate_limiter.check_once(
        "social-login",
        f"{ip_key}:{payload.provider}:{email_key}",
        max_attempts=12,
        window_seconds=300,
    ):
        raise errors.bad_request("Too many sign-in attempts. Try again later.")
    service = AuthService(db)
    return service.social_login(
        provider=payload.provider,
        id_token=payload.id_token,
        email=payload.email,
        first_name=payload.first_name,
        last_name=payload.last_name,
        device_name=payload.device_name,
        platform=payload.platform,
        request_ip=ip_key,
    )


@router.post("/refresh", response_model=AuthResponse)
def refresh(payload: RefreshRequest, db: Session = Depends(db_session)):
    return AuthService(db).refresh(refresh_token=payload.refresh_token)


@router.post("/logout", response_model=MessageResponse)
def logout(payload: LogoutRequest, request: Request, db: Session = Depends(db_session)):
    ip_key = request.client.host if request.client else None
    AuthService(db).logout(refresh_token=payload.refresh_token, request_ip=ip_key)
    return MessageResponse(message="Logged out")


@router.post("/forgot-password", response_model=MessageResponse)
def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    ip_key = request.client.host if request.client else "unknown"
    if not rate_limiter.check_once(
        "forgot-password",
        f"{ip_key}:{payload.email.lower()}",
        max_attempts=6,
        window_seconds=900,
    ):
        raise errors.bad_request("Too many requests. Try again later.")
    AuthService(db).forgot_password(email=payload.email, request_ip=ip_key)
    return MessageResponse(message="If account exists, reset instructions were sent")


@router.post("/reset-password", response_model=MessageResponse)
def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    # Re-audit fix: every other auth endpoint that takes untrusted input is
    # rate-limited (login, forgot-password, social-login) — this one wasn't,
    # despite accepting an attacker-suppliable token string on every request.
    # Tokens are signed JWTs (infeasible to brute-force), so this is about
    # bounding endpoint abuse/probing, not token guessing specifically.
    ip_key = request.client.host if request.client else "unknown"
    if not rate_limiter.check_once(
        "reset-password", ip_key, max_attempts=10, window_seconds=900,
    ):
        raise errors.bad_request("Too many requests. Try again later.")
    try:
        token_payload = decode_token(payload.token)
        if token_payload.get("type") != "reset_password":
            raise errors.bad_request("Invalid token")
    except jwt.PyJWTError:
        raise errors.bad_request("Invalid token")

    audit_ip = request.client.host if request.client else None
    AuthService(db).reset_password(
        token_payload=token_payload, new_password=payload.new_password, request_ip=audit_ip,
    )
    return MessageResponse(message="Password updated")


@router.post("/verify-email", response_model=MessageResponse)
def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    # Re-audit fix: same rationale as reset_password above.
    ip_key = request.client.host if request.client else "unknown"
    if not rate_limiter.check_once(
        "verify-email", ip_key, max_attempts=10, window_seconds=900,
    ):
        raise errors.bad_request("Too many requests. Try again later.")
    try:
        token_payload = decode_token(payload.token)
        if token_payload.get("type") != "verify_email":
            raise errors.bad_request("Invalid token")
    except jwt.PyJWTError:
        raise errors.bad_request("Invalid token")

    audit_ip = request.client.host if request.client else None
    AuthService(db).verify_email(token_payload=token_payload, request_ip=audit_ip)
    return MessageResponse(message="Email verified")


@router.post("/resend-verification", response_model=MessageResponse)
def resend_verification(
    user=Depends(current_user),
    db: Session = Depends(db_session),
    rate_limiter: RateLimiterService = Depends(limiter),
):
    if user is None:
        raise errors.unauthorized("Not authenticated")
    # Throttle to prevent verification-email bombing: up to 3 sends per hour per
    # user, each at least 1 minute apart. After the 3rd, locked for the rest of
    # the hour.
    status, secs = rate_limiter.check_resend(str(user.id))
    if status == "minute":
        raise errors.bad_request(
            f"Please wait {secs} seconds before requesting another email."
        )
    if status == "hour":
        minutes = max(1, secs // 60)
        raise errors.bad_request(
            "Too many requests. You can resend up to 3 times per hour — "
            f"please try again in about {minutes} minute(s)."
        )
    AuthService(db).resend_verification(user=user)
    # Generic response — never reveals verification state to the caller.
    return MessageResponse(
        message="If your email is unverified, a new verification link has been sent."
    )


@router.get("/me", response_model=AuthUserOut)
def me(user=Depends(current_user)):
    if user is None:
        raise errors.unauthorized("Not authenticated")
    return user


@router.patch("/me", response_model=AuthUserOut)
def update_me(
    payload: UpdateProfileRequest,
    user=Depends(current_user),
    db: Session = Depends(db_session),
):
    if user is None:
        raise errors.unauthorized("Not authenticated")
    service = AuthService(db)
    return service.update_profile(
        user=user,
        first_name=payload.first_name,
        last_name=payload.last_name,
    )


@router.delete("/me", response_model=MessageResponse)
def delete_me(
    payload: DeleteAccountRequest,
    request: Request,
    user=Depends(current_user),
    db: Session = Depends(db_session),
):
    """Permanently deletes the signed-in user's account and all server-side
    data (App Store 5.1.1(v), Google Play account deletion)."""
    if user is None:
        raise errors.unauthorized("Not authenticated")
    audit_ip = request.client.host if request.client else None
    AuthService(db).delete_account(
        user=user,
        request_ip=audit_ip,
        apple_authorization_code=payload.apple_authorization_code,
    )
    return MessageResponse(message="Account deleted")
