"""Sign in with Apple token revocation on account deletion (App Store
guideline 5.1.1(v)), plus a regression test for the missing `cryptography`
dependency that made every real Apple sign-in fail.

Uses locally generated EC (P-256) and RSA keys in place of the real .p8 key
and Apple's JWKS, and a fake HTTP client in place of appleid.apple.com.
"""

import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.core.security import create_access_token
from app.main import create_application
from app.models.finance import AuditLog
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.services import apple_revocation
from app.services.apple_revocation import (
    REVOKE_URL,
    TOKEN_URL,
    AppleAccountMismatchError,
    AppleRevocationError,
    AppleTokenRevoker,
)
from app.services.auth_service import AuthService

TEAM_ID = "TEAM123456"
KEY_ID = "KEY1234567"
CLIENT_ID = "autisync.smartspend"

_EC_KEY = ec.generate_private_key(ec.SECP256R1())
_EC_PEM = _EC_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def apple_configured(monkeypatch):
    monkeypatch.setattr(settings, "apple_team_id", TEAM_ID)
    monkeypatch.setattr(settings, "apple_key_id", KEY_ID)
    # As it would arrive from a one-line .env value.
    monkeypatch.setattr(settings, "apple_private_key", _EC_PEM.replace("\n", "\\n"))
    monkeypatch.setattr(settings, "apple_client_id", CLIENT_ID)
    # Apple's JWKS -> our test RSA public key.
    monkeypatch.setattr(
        type(AppleTokenRevoker._jwk_client),
        "get_signing_key_from_jwt",
        lambda self, token: SimpleNamespace(key=_RSA_KEY.public_key()),
    )


def _apple_id_token(sub: str, *, aud: str = CLIENT_ID) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iss": "https://appleid.apple.com", "aud": aud, "sub": sub, "iat": now, "exp": now + 600},
        _RSA_KEY,
        algorithm="RS256",
    )


class _Resp:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body


class _FakeApple:
    """Stands in for `requests`: records every POST, answers like Apple."""

    def __init__(self, *, sub: str, token_status: int = 200, revoke_status: int = 200):
        self.sub = sub
        self.token_status = token_status
        self.revoke_status = revoke_status
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, data, timeout):
        self.calls.append((url, data))
        if url == TOKEN_URL:
            if self.token_status != 200:
                return _Resp(self.token_status, {"error": "invalid_grant"})
            return _Resp(
                200,
                {
                    "access_token": "apple-access",
                    "refresh_token": "apple-refresh",
                    "id_token": _apple_id_token(self.sub),
                    "token_type": "Bearer",
                },
            )
        if url == REVOKE_URL:
            return _Resp(self.revoke_status)
        raise AssertionError(f"unexpected URL {url}")


# ---- Regression: PyJWT can actually verify Apple's RS256 tokens ------------


def test_pyjwt_has_cryptography_backend():
    # Without `cryptography`, PyJWKClient raises MissingCryptographyError and
    # every Apple sign-in fails as "Invalid Apple identity token".
    assert jwt.algorithms.has_crypto
    assert "RS256" in jwt.algorithms.get_default_algorithms()
    assert "ES256" in jwt.algorithms.get_default_algorithms()


def test_real_apple_identity_token_verification_succeeds(monkeypatch):
    monkeypatch.setattr(
        type(AuthService._apple_jwk_client),
        "get_signing_key_from_jwt",
        lambda self, token: SimpleNamespace(key=_RSA_KEY.public_key()),
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": "https://appleid.apple.com",
            "aud": "autisync.smartspend",
            "sub": "001234.realsub.0001",
            "email": "real@example.com",
            "email_verified": "true",
            "iat": now,
            "exp": now + 600,
        },
        _RSA_KEY,
        algorithm="RS256",
    )
    profile = AuthService.__new__(AuthService)._verify_apple_token(
        id_token=token, fallback_email=None, fallback_first_name=None, fallback_last_name=None,
    )
    assert profile["apple_sub"] == "001234.realsub.0001"
    assert profile["email"] == "real@example.com"


# ---- Unit: AppleTokenRevoker ----------------------------------------------


def test_client_secret_is_es256_signed_with_apples_required_claims(apple_configured):
    secret = AppleTokenRevoker().client_secret()
    header = jwt.get_unverified_header(secret)
    assert header["alg"] == "ES256"
    assert header["kid"] == KEY_ID
    claims = jwt.decode(
        secret,
        _EC_KEY.public_key(),
        algorithms=["ES256"],
        audience="https://appleid.apple.com",
        options={"verify_exp": False},
    )
    assert claims["iss"] == TEAM_ID
    assert claims["sub"] == CLIENT_ID
    assert claims["exp"] - claims["iat"] <= 15777000  # Apple's 6-month cap


def test_revoke_exchanges_code_then_revokes_refresh_token(apple_configured):
    fake = _FakeApple(sub="001.sub.1")
    AppleTokenRevoker(http=fake).revoke_with_authorization_code(
        authorization_code="one-time-code", expected_sub="001.sub.1"
    )

    assert [url for url, _ in fake.calls] == [TOKEN_URL, REVOKE_URL]
    token_req, revoke_req = fake.calls[0][1], fake.calls[1][1]
    assert token_req["grant_type"] == "authorization_code"
    assert token_req["code"] == "one-time-code"
    assert token_req["client_id"] == CLIENT_ID
    assert revoke_req["token"] == "apple-refresh"
    assert revoke_req["token_type_hint"] == "refresh_token"
    assert revoke_req["client_secret"] == token_req["client_secret"]


def test_revoke_refuses_a_different_apple_id(apple_configured):
    fake = _FakeApple(sub="someone.else")
    with pytest.raises(AppleAccountMismatchError):
        AppleTokenRevoker(http=fake).revoke_with_authorization_code(
            authorization_code="one-time-code", expected_sub="001.sub.1"
        )
    assert [url for url, _ in fake.calls] == [TOKEN_URL]  # never revoked


def test_revoke_surfaces_apple_errors(apple_configured):
    fake = _FakeApple(sub="001.sub.1", token_status=400)
    with pytest.raises(AppleRevocationError, match="invalid_grant"):
        AppleTokenRevoker(http=fake).revoke_with_authorization_code(
            authorization_code="stale-code", expected_sub="001.sub.1"
        )


def test_not_configured_without_key(monkeypatch):
    monkeypatch.setattr(settings, "apple_private_key", "")
    assert AppleTokenRevoker.is_configured() is False


# ---- Feature: account deletion with a real database ------------------------


class _RecordingRevoker:
    def __init__(self, *, configured=True, error: Exception | None = None):
        self.configured = configured
        self.error = error
        self.calls: list[dict] = []

    def is_configured(self):
        return self.configured

    def revoke_with_authorization_code(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error


def _apple_user(db) -> User:
    return UserRepository(db).create(
        email=f"apple-del-{uuid.uuid4().hex}@example.com",
        password_hash="x",
        first_name="A",
        last_name="B",
        apple_sub=f"apple-{uuid.uuid4().hex}",
    )


def _deletion_audit(db, user_id) -> AuditLog:
    return db.scalars(
        select(AuditLog).where(
            AuditLog.action == "auth.account_deleted", AuditLog.resource_id == str(user_id)
        )
    ).one()


def test_delete_apple_account_revokes_then_deletes(real_db):
    user = _apple_user(real_db)
    user_id, sub = user.id, user.apple_sub
    revoker = _RecordingRevoker()

    AuthService(real_db).delete_account(
        user=user, apple_authorization_code="code-123456", apple_revoker=revoker
    )
    real_db.expire_all()

    assert revoker.calls == [{"authorization_code": "code-123456", "expected_sub": sub}]
    assert real_db.get(User, user_id) is None
    assert _deletion_audit(real_db, user_id).metadata_json == {
        "apple_linked": True,
        "apple_token_revoked": True,
    }


def test_wrong_apple_id_aborts_deletion(real_db):
    user = _apple_user(real_db)
    revoker = _RecordingRevoker(error=AppleAccountMismatchError())

    with pytest.raises(HTTPException) as exc:
        AuthService(real_db).delete_account(
            user=user, apple_authorization_code="code-123456", apple_revoker=revoker
        )
    assert exc.value.status_code == 400
    real_db.expire_all()
    assert real_db.get(User, user.id) is not None


def test_apple_outage_never_blocks_deletion(real_db):
    user = _apple_user(real_db)
    user_id = user.id
    revoker = _RecordingRevoker(error=AppleRevocationError("Apple returned 503"))

    AuthService(real_db).delete_account(
        user=user, apple_authorization_code="code-123456", apple_revoker=revoker
    )
    real_db.expire_all()

    assert real_db.get(User, user_id) is None
    assert _deletion_audit(real_db, user_id).metadata_json["apple_token_revoked"] is False


@pytest.mark.parametrize("configured, code", [(False, "code-123456"), (True, None)])
def test_deletion_proceeds_without_revocation_when_unconfigured_or_no_code(real_db, configured, code):
    user = _apple_user(real_db)
    user_id = user.id
    revoker = _RecordingRevoker(configured=configured)

    AuthService(real_db).delete_account(
        user=user, apple_authorization_code=code, apple_revoker=revoker
    )
    real_db.expire_all()

    assert revoker.calls == []
    assert real_db.get(User, user_id) is None


def test_endpoint_reports_apple_link_and_passes_code_through(real_db, monkeypatch):
    user = _apple_user(real_db)
    user_id = user.id
    revoker = _RecordingRevoker()
    monkeypatch.setattr("app.services.auth_service.AppleTokenRevoker", lambda: revoker)
    token, _ = create_access_token(str(user.id))
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(create_application())

    me = client.get("/api/v1/auth/me", headers=headers).json()
    assert me["apple_linked"] is True

    resp = client.request(
        "DELETE",
        "/api/v1/auth/me",
        headers=headers,
        json={"confirmation": "DELETE", "apple_authorization_code": "fresh-apple-code"},
    )
    assert resp.status_code == 200
    assert revoker.calls[0]["authorization_code"] == "fresh-apple-code"
    real_db.expire_all()
    assert real_db.get(User, user_id) is None


def test_password_user_is_not_apple_linked(real_db):
    user = UserRepository(real_db).create(
        email=f"pw-{uuid.uuid4().hex}@example.com", password_hash="x", first_name="A", last_name="B"
    )
    token, _ = create_access_token(str(user.id))
    me = TestClient(create_application()).get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    ).json()
    assert me["apple_linked"] is False


def test_module_uses_requests_by_default():
    assert AppleTokenRevoker()._http is apple_revocation.requests
