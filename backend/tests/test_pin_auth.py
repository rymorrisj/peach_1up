"""Tests for PIN-based account switching and account lockout.

PIN verification is POST /api/v1/auth/switch (api/routes/auth.py:switch_user);
there is no /auth/verify-pin endpoint. Account unlock is
POST /api/v1/user-items/{user_item_id}/unlock (api/routes/users.py).
"""

import pytest
from argon2 import PasswordHasher


@pytest.fixture
def mem_session():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, Session, create_engine
    from backend.models.user import UserItem  # noqa: F401
    from backend.models.drive import Drive  # noqa: F401

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


class _FakeSettings:
    def get(self, key, default=None):
        return default


def _use_cookie(client, value):
    """Make *value* the only peach_token the client sends, dropping any left by a login."""
    client.cookies.clear()
    client.cookies.set("peach_token", value)


@pytest.fixture
def app_client(mem_session, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import auth, users
    from backend.core.database import get_db

    import backend.core.settings as settings_mod

    monkeypatch.setattr(settings_mod, "get_settings", lambda: _FakeSettings())

    # Tests hash PINs with a bare argon2 PasswordHasher (no pepper), so the
    # verify side must not apply whatever PIN_PEPPER happens to be set in the
    # developer's local .env, otherwise every "correct PIN" check 401s.
    import backend.service.utils.pin_hashing as pin_hashing_mod

    monkeypatch.setattr(pin_hashing_mod, "get_pin_pepper", lambda: "")

    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(users.router)
    app.dependency_overrides[get_db] = lambda: mem_session

    # A loopback peer: setup-owner refuses any other client.
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield client


@pytest.fixture
def owner(mem_session):
    from backend.models.user import UserItem

    ph = PasswordHasher()
    u = UserItem(
        name="Owner",
        is_owner=True,
        is_admin=True,
        pin_required=True,
        can_launch_media=True,
        pin_hash=ph.hash("1234"),
    )
    mem_session.add(u)
    mem_session.commit()
    mem_session.refresh(u)
    return u


class TestPinVerification:
    def test_correct_pin_returns_200_and_sets_cookie(self, app_client, owner):
        resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})

        assert resp.status_code == 200
        assert "peach_token" in resp.cookies

    def test_wrong_pin_returns_401_and_increments_failed_attempts(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "0000"})

        assert resp.status_code == 401
        refreshed = mem_session.get(UserItem, owner.id)
        assert refreshed.failed_pin_attempts == 1

    def test_fourth_wrong_pin_locks_account(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        for _ in range(3):
            resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "0000"})
            assert resp.status_code == 401

        resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "0000"})
        assert resp.status_code == 401

        refreshed = mem_session.get(UserItem, owner.id)
        assert refreshed.failed_pin_attempts == 4
        assert refreshed.is_locked is True

    def test_locked_account_rejects_correct_pin_with_403(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        owner_row = mem_session.get(UserItem, owner.id)
        owner_row.is_locked = True
        mem_session.add(owner_row)
        mem_session.commit()

        resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        assert resp.status_code == 403


class TestSessionInvalidation:
    def test_new_login_invalidates_old_session(self, app_client, owner):
        resp1 = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        assert resp1.status_code == 200
        cookie1 = resp1.cookies.get("peach_token")

        resp2 = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        assert resp2.status_code == 200
        cookie2 = resp2.cookies.get("peach_token")

        assert cookie1 != cookie2

        _use_cookie(app_client, cookie1)
        stale = app_client.get("/api/v1/auth/me")
        assert stale.status_code == 401

        _use_cookie(app_client, cookie2)
        fresh = app_client.get("/api/v1/auth/me")
        assert fresh.status_code == 200


class TestForceLogout:
    def test_force_logout_invalidates_target_session(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False, pin_required=False)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        sub_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": sub.id, "pin": ""})
        assert sub_resp.status_code == 200
        sub_cookie = sub_resp.cookies.get("peach_token")
        _use_cookie(app_client, sub_cookie)
        assert app_client.get("/api/v1/auth/me").status_code == 200

        owner_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        owner_cookie = owner_resp.cookies.get("peach_token")

        _use_cookie(app_client, owner_cookie)
        force_resp = app_client.post(
            f"/api/v1/user-items/{sub.id}/force-logout",
        )
        assert force_resp.status_code == 200

        _use_cookie(app_client, sub_cookie)
        after = app_client.get("/api/v1/auth/me")
        assert after.status_code == 401

    def test_force_logout_against_owner_returns_403(self, app_client, owner):
        owner_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        owner_cookie = owner_resp.cookies.get("peach_token")

        _use_cookie(app_client, owner_cookie)
        resp = app_client.post(
            f"/api/v1/user-items/{owner.id}/force-logout",
        )
        assert resp.status_code == 403


class TestSetupOwnerSession:
    def test_setup_owner_from_a_remote_client_returns_403(self, app_client, mem_session):
        from fastapi.testclient import TestClient
        from sqlmodel import select
        from backend.models.user import UserItem

        remote = TestClient(app_client.app, client=("192.168.1.100", 50000))
        resp = remote.post(
            "/api/v1/auth/setup-owner",
            json={"name": "Boss", "pin": "5678", "confirm_pin": "5678"},
        )

        assert resp.status_code == 403, resp.text
        assert "peach_token" not in resp.cookies
        assert mem_session.exec(select(UserItem)).first() is None

    def test_setup_owner_session_validates(self, app_client, mem_session):
        from backend.core.identity import parse_session_cookie, validate_session

        resp = app_client.post(
            "/api/v1/auth/setup-owner",
            json={"name": "Boss", "pin": "5678", "confirm_pin": "5678"},
        )
        assert resp.status_code == 200, resp.text
        cookie = resp.cookies.get("peach_token")
        assert cookie is not None

        parsed = parse_session_cookie(cookie)
        assert parsed is not None
        user = validate_session(mem_session, parsed[0], parsed[1])
        assert user is not None
        assert user.name == "Boss"

    def test_setup_owner_sets_identity_token_secret_explicitly(self, app_client, mem_session):
        """Regression: setup_owner must not depend on issue_session's lazy
        backfill, it's the primary first-run creation path, not a defensive
        fallback case like the CLI owner-recovery script."""
        from sqlmodel import select
        from backend.models.user import UserItem

        resp = app_client.post(
            "/api/v1/auth/setup-owner",
            json={"name": "Boss", "pin": "5678", "confirm_pin": "5678"},
        )
        assert resp.status_code == 200, resp.text

        owner = mem_session.exec(select(UserItem).where(UserItem.is_owner.is_(True))).first()
        assert owner.identity_token_secret is not None


class TestUpdateUser:
    """PATCH /api/v1/user-items/{user_item_id}, Manage User edit flow (Flow 10 in dev_docs/AUTH.md)."""

    def _cookie(self, mem_session, user):
        from backend.core.identity import issue_session

        token, _expires_at = issue_session(mem_session, user)
        return f"{user.id}.{token}"

    def test_self_edit_without_can_manage_users_is_rejected(self, app_client, mem_session):
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False, can_manage_users=False)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, sub))
        resp = app_client.patch(
            f"/api/v1/user-items/{sub.id}",
            json={"name": "New Name"},
        )
        assert resp.status_code == 403

    def test_self_edit_name_succeeds_with_can_manage_users(self, app_client, mem_session):
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False, can_manage_users=True)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, sub))
        resp = app_client.patch(
            f"/api/v1/user-items/{sub.id}",
            json={"name": "New Name"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "New Name"

    def test_self_edit_password_pin_succeeds_with_can_manage_users(self, app_client, mem_session):
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False, can_manage_users=True)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, sub))
        resp = app_client.post(
            f"/api/v1/user-items/{sub.id}/reset-pin",
            json={"pin": "4321"},
        )
        assert resp.status_code == 200, resp.text
        refreshed = mem_session.get(UserItem, sub.id)
        assert refreshed.pin_hash is not None

    @pytest.mark.parametrize(
        "body",
        [
            {"is_admin": True},
            {"can_manage_users": True},
            {"can_manage_settings": True},
            {"session_token_ttl": 60},
            {"name": "New Name", "is_admin": True},
        ],
    )
    def test_self_edit_permission_flags_or_ttl_rejected_even_with_can_manage_users(self, app_client, mem_session, body):
        """A well-formed PATCH that touches anything besides `name` must be rejected
        server-side for a self-editing non-owner/non-admin, regardless of can_manage_users."""
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False, can_manage_users=True)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, sub))
        resp = app_client.patch(
            f"/api/v1/user-items/{sub.id}",
            json=body,
        )
        assert resp.status_code == 403

        refreshed = mem_session.get(UserItem, sub.id)
        assert refreshed.is_admin is False
        assert refreshed.session_token_ttl is None

    def test_non_admin_cannot_patch_another_users_permission_flags(self, app_client, mem_session):
        from backend.models.user import UserItem

        actor = UserItem(name="Kid", is_owner=False, is_admin=False, can_manage_users=True)
        other = UserItem(name="Other Kid", is_owner=False, is_admin=False)
        mem_session.add_all([actor, other])
        mem_session.commit()
        mem_session.refresh(actor)
        mem_session.refresh(other)

        _use_cookie(app_client, self._cookie(mem_session, actor))
        resp = app_client.patch(
            f"/api/v1/user-items/{other.id}",
            json={"is_admin": True},
        )
        assert resp.status_code == 403

        refreshed = mem_session.get(UserItem, other.id)
        assert refreshed.is_admin is False

    def test_owner_can_edit_another_users_permissions(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        sub = UserItem(name="Kid", is_owner=False, is_admin=False)
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, owner))
        resp = app_client.patch(
            f"/api/v1/user-items/{sub.id}",
            json={"is_admin": True, "can_manage_settings": True, "session_token_ttl": 120},
        )
        assert resp.status_code == 200, resp.text

        refreshed = mem_session.get(UserItem, sub.id)
        assert refreshed.is_admin is True
        assert refreshed.can_manage_settings is True
        assert refreshed.session_token_ttl == 120

    def test_admin_cannot_escalate_privilege_fields(self, app_client, mem_session):
        from backend.models.user import UserItem

        admin = UserItem(name="Admin", is_owner=False, is_admin=True)
        sub = UserItem(name="Kid", is_owner=False, is_admin=False)
        mem_session.add_all([admin, sub])
        mem_session.commit()
        mem_session.refresh(admin)
        mem_session.refresh(sub)

        _use_cookie(app_client, self._cookie(mem_session, admin))
        resp = app_client.patch(
            f"/api/v1/user-items/{sub.id}",
            json={"can_manage_controllerMapping": True},
        )
        # P2.4: can_manage_controllerMapping is a privilege field; only the owner may set it.
        assert resp.status_code == 403

        refreshed = mem_session.get(UserItem, sub.id)
        assert refreshed.can_manage_controllerMapping is False

    def test_owner_as_edit_target_is_rejected(self, app_client, mem_session, owner):
        _use_cookie(app_client, self._cookie(mem_session, owner))
        resp = app_client.patch(
            f"/api/v1/user-items/{owner.id}",
            json={"name": "Renamed"},
        )
        assert resp.status_code == 403


class TestUnlockSubAccount:
    def test_owner_can_unlock_sub_account(self, app_client, mem_session, owner):
        from backend.core.identity import issue_session
        from backend.models.user import UserItem

        sub = UserItem(
            name="Kid",
            is_owner=False,
            is_admin=False,
            pin_required=True,
            is_locked=True,
            failed_pin_attempts=4,
            pin_hash=PasswordHasher().hash("4321"),
        )
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        owner_token, _expires_at = issue_session(mem_session, owner)

        _use_cookie(app_client, f"{owner.id}.{owner_token}")
        resp = app_client.post(
            f"/api/v1/user-items/{sub.id}/unlock",
        )

        assert resp.status_code == 200
        refreshed = mem_session.get(UserItem, sub.id)
        assert refreshed.is_locked is False
        assert refreshed.failed_pin_attempts == 0


class TestLogoutAndRefreshSession:
    """POST /api/v1/auth/logout and POST /api/v1/auth/refresh.

    One active session per user, and session_token_hash is the only
    revocation surface. Refresh leaves the token untouched and moves only
    session_token_expires_at."""

    def test_logout_clears_session_hash_in_db_and_invalidates_cookie(self, app_client, mem_session, owner):
        from backend.models.user import UserItem

        login_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        assert login_resp.status_code == 200
        cookie = login_resp.cookies.get("peach_token")

        before = mem_session.get(UserItem, owner.id)
        assert before.session_token_hash is not None

        _use_cookie(app_client, cookie)
        logout_resp = app_client.post("/api/v1/auth/logout")
        assert logout_resp.status_code == 200

        after = mem_session.get(UserItem, owner.id)
        assert after.session_token_hash is None

        _use_cookie(app_client, cookie)
        me_resp = app_client.get("/api/v1/auth/me")
        assert me_resp.status_code == 401

    def test_refresh_moves_expiry_forward_and_sets_new_cookie(self, app_client, mem_session):
        from backend.models.user import UserItem

        sub = UserItem(
            name="Kid",
            is_owner=False,
            is_admin=False,
            pin_required=False,
            session_token_ttl=60,
        )
        mem_session.add(sub)
        mem_session.commit()
        mem_session.refresh(sub)

        login_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": sub.id, "pin": ""})
        assert login_resp.status_code == 200
        cookie = login_resp.cookies.get("peach_token")

        before = mem_session.get(UserItem, sub.id).session_token_expires_at
        assert before is not None

        _use_cookie(app_client, cookie)
        refresh_resp = app_client.post("/api/v1/auth/refresh")
        assert refresh_resp.status_code == 200
        assert "peach_token" in refresh_resp.cookies

        after = mem_session.get(UserItem, sub.id).session_token_expires_at
        assert after > before

    def test_refresh_with_expired_session_returns_401(self, app_client, mem_session, owner):
        from datetime import datetime, timedelta, timezone
        from backend.models.user import UserItem

        login_resp = app_client.post("/api/v1/auth/switch", json={"user_item_id": owner.id, "pin": "1234"})
        assert login_resp.status_code == 200
        cookie = login_resp.cookies.get("peach_token")

        # Backdate the DB row directly rather than waiting on a real ttl,
        # the owner fixture sets no session_token_ttl so issue_session would
        # otherwise leave expires_at unset (never-expiring).
        row = mem_session.get(UserItem, owner.id)
        row.session_token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        mem_session.add(row)
        mem_session.commit()

        _use_cookie(app_client, cookie)
        resp = app_client.post("/api/v1/auth/refresh")

        assert resp.status_code == 401

    def test_refresh_with_no_cookie_returns_401(self, app_client):
        resp = app_client.post("/api/v1/auth/refresh")

        assert resp.status_code == 401
        assert "peach_token" not in resp.cookies
