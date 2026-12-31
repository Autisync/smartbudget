"""Account deletion (App Store guideline 5.1.1(v), Google Play account
deletion policy): DELETE /api/v1/auth/me must permanently remove the user and
every row of their data, revoke all sessions, and leave only an anonymous
audit entry behind.
"""

import uuid
from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.security import create_access_token
from app.main import create_application
from app.models.auth_session import AuthSession
from app.models.finance import AuditLog, Budget, MoneyDirection, Transaction
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.services.auth_service import AuthService


def _make_user(db, *, apple_sub: str | None = None) -> User:
    return UserRepository(db).create(
        email=f"delete-me-{uuid.uuid4().hex}@example.com",
        password_hash="not-a-real-hash",
        first_name="Del",
        last_name="Ete",
        apple_sub=apple_sub,
    )


def _seed_data(db, user: User) -> None:
    db.add(
        Transaction(
            user_id=user.id,
            amount=Decimal("12.50"),
            currency="USD",
            direction=MoneyDirection.expense,
            category="food",
            occurred_on=date.today(),
            metadata_json={},
        )
    )
    db.add(
        Budget(
            user_id=user.id,
            category="food",
            monthly_limit=Decimal("300.00"),
        )
    )
    db.commit()


def _count(db, model, user_id) -> int:
    return db.scalar(select(func.count()).select_from(model).where(model.user_id == user_id))


# ---- Unit: AuthService.delete_account ------------------------------------


def test_delete_account_removes_user_and_all_owned_rows(real_db):
    user = _make_user(real_db, apple_sub=f"apple-{uuid.uuid4().hex}")
    _seed_data(real_db, user)
    AuthService(real_db)._issue_tokens(
        user_id=str(user.id), device_name="iPhone", platform="ios", user=user
    )
    user_id = user.id
    assert _count(real_db, Transaction, user_id) == 1
    assert _count(real_db, AuthSession, user_id) == 1

    AuthService(real_db).delete_account(user=user, request_ip="203.0.113.9")
    real_db.expire_all()

    assert real_db.get(User, user_id) is None
    assert _count(real_db, Transaction, user_id) == 0
    assert _count(real_db, Budget, user_id) == 0
    assert _count(real_db, AuthSession, user_id) == 0

    audit = real_db.scalars(
        select(AuditLog).where(
            AuditLog.action == "auth.account_deleted",
            AuditLog.resource_id == str(user_id),
        )
    ).one()
    assert audit.actor_user_id is None
    assert audit.ip_address == "203.0.113.9"
    assert audit.metadata_json == {"apple_linked": True, "apple_token_revoked": False}


def test_deleted_email_can_sign_up_again(real_db):
    user = _make_user(real_db)
    email = user.email
    old_id = user.id
    AuthService(real_db).delete_account(user=user)
    # The unique email is freed, so the person can create a fresh account.
    recreated = UserRepository(real_db).create(
        email=email, password_hash="x", first_name="New", last_name="User"
    )
    assert recreated.id != old_id


# ---- Feature: the HTTP endpoint ------------------------------------------


def test_delete_me_endpoint_deletes_account_and_locks_out_tokens(real_db):
    user = _make_user(real_db)
    _seed_data(real_db, user)
    auth = AuthService(real_db)._issue_tokens(
        user_id=str(user.id), device_name="iPhone", platform="ios", user=user
    )
    user_id = user.id
    headers = {"Authorization": f"Bearer {auth.access_token}"}
    client = TestClient(create_application())

    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200

    resp = client.request(
        "DELETE", "/api/v1/auth/me", headers=headers, json={"confirmation": "DELETE"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"message": "Account deleted"}

    real_db.expire_all()
    assert real_db.get(User, user_id) is None
    assert _count(real_db, Transaction, user_id) == 0

    # The still-unexpired access token no longer works anywhere...
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.get("/api/v1/finance/transactions", headers=headers).status_code == 401
    # ...and the refresh token can't mint new ones.
    refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": auth.refresh_token})
    assert refreshed.status_code in (400, 401)


def test_delete_me_requires_explicit_confirmation(real_db):
    user = _make_user(real_db)
    token, _ = create_access_token(str(user.id))
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(create_application())

    for body in (None, {}, {"confirmation": "delete"}, {"confirmation": "yes"}):
        resp = client.request("DELETE", "/api/v1/auth/me", headers=headers, json=body)
        assert resp.status_code == 422, body

    real_db.expire_all()
    assert real_db.get(User, user.id) is not None


def test_delete_me_requires_authentication():
    client = TestClient(create_application())
    resp = client.request("DELETE", "/api/v1/auth/me", json={"confirmation": "DELETE"})
    assert resp.status_code == 401
