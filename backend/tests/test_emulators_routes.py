"""Route-level (TestClient/HTTP) tests for backend/api/routes/emulators.py.

Scoped to the is_admin-gated process-isolation surface
(install/sandbox/delete/xemu-asset-paths/status/confirm-token); the
rom-packs sub-router is covered in test_rom_pack.py. Covers:

    - is_admin gating (403 for non-admin) on: POST /{slug}/install,
      GET /{slug}/status, DELETE /{slug}, GET/PATCH /xemu/asset-paths,
      GET /sandbox-state/confirm-token, DELETE /sandbox-state
    - PATCH /{slug}/sandbox is owner only, an admin gets 403
    - the gate runs before the route's own body logic (a garbage slug still
      403s a non-admin rather than 404ing first)
    - owner bypasses the gate without the is_admin flag
    - GET "" (catalog list) returns 401 with no session; every logged in user
      gets the list, and only the owner gets install_path
    - GET /{slug}/confirm-token needs the same is_admin gate as DELETE /{slug}
    - GET /attribution carries no permission dependency and is reachable with
      no active user

In-memory SQLModel SQLite + StaticPool + get_active_user/get_db dependency
overrides, as in test_drives_routes.py. These tests never boot the app
lifespan, so settings access (_settings.get/set_flag) is monkeypatched the
way test_emulator_catalog.py does it instead of running settings.init().
"""

import pytest

from backend.tests.test_normalise_path import app_root, protected_target  # noqa: F401, shared fixtures

REAL_SLUG = "dosbox-x"  # config/emulators/dosbox-x.toml exists on disk


@pytest.fixture
def mem_db_session():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, Session, create_engine
    import backend.models  # noqa: F401, registers all table models with SQLModel.metadata

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _make_user(db, **overrides):
    from backend.models.user import UserItem

    kwargs = dict(name="UserItem", is_owner=False, is_admin=False)
    kwargs.update(overrides)
    user = UserItem(**kwargs)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def http_client(mem_db_session, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import emulators
    from backend.core.database import get_db

    # Route bodies that get past the permission gate touch _settings.get/
    # set_flag, which raise RuntimeError unless settings.init() ran. These
    # tests never boot the real lifespan, so stub both the same way
    # test_emulator_catalog.py does for the same reason.
    monkeypatch.setattr(emulators._settings, "get", lambda key, default=None: default)
    monkeypatch.setattr(emulators._settings, "set_flag", lambda key, value: None)

    app = FastAPI()
    app.include_router(emulators.router)
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session, app


def _set_active_user(app, user):
    from backend.core.dependencies import get_active_user

    app.dependency_overrides[get_active_user] = lambda: user


@pytest.mark.parametrize("field", ["bootrom", "flashrom", "hdd_image", "eeprom_image"])
def test_xemu_asset_path_refuses_an_app_owned_path(
    http_client,
    monkeypatch,
    tmp_path,
    protected_target,  # noqa: F811
    field,
):
    from backend.api.routes import emulators

    c, db, app = http_client
    toml_path = tmp_path / "xemu.toml"
    monkeypatch.setattr(emulators, "_xemu_toml_path", lambda: toml_path)
    _set_active_user(app, _make_user(db, is_owner=True))

    resp = c.patch("/api/v1/emulator-items/xemu/asset-paths", json={field: protected_target})

    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "This path cannot be used."}
    assert not toml_path.exists()


# ---------------------------------------------------------------------------
# is_admin gate, 403 for non-admin
# ---------------------------------------------------------------------------


class TestIsAdminGate:
    def test_install_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.post(f"/api/v1/emulator-items/{REAL_SLUG}/install")

        assert resp.status_code == 403, resp.text

    def test_status_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/status")

        assert resp.status_code == 403, resp.text

    def test_sandbox_patch_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.patch(f"/api/v1/emulator-items/{REAL_SLUG}/sandbox", json={"skip_cpu_limit": True})

        assert resp.status_code == 403, resp.text

    def test_delete_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.request(
            "DELETE",
            f"/api/v1/emulator-items/{REAL_SLUG}",
            json={"confirmation_token": "garbage"},
        )

        assert resp.status_code == 403, resp.text

    def test_xemu_asset_paths_get_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/emulator-items/xemu/asset-paths")

        assert resp.status_code == 403, resp.text

    def test_xemu_asset_paths_patch_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.patch("/api/v1/emulator-items/xemu/asset-paths", json={"bootrom": "/some/path"})

        assert resp.status_code == 403, resp.text

    def test_sandbox_state_confirm_token_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/emulator-items/sandbox-state/confirm-token")

        assert resp.status_code == 403, resp.text

    def test_sandbox_state_delete_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.request(
            "DELETE",
            "/api/v1/emulator-items/sandbox-state",
            json={"confirmation_token": "garbage"},
        )

        assert resp.status_code == 403, resp.text

    def test_gate_runs_before_existence_check(self, http_client):
        """A non-admin gets 403 on a nonexistent slug, not 404, the
        permission dependency resolves before the route body's get_emulator
        lookup ever runs."""
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/emulator-items/not-a-real-slug/status")

        assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# Owner bypass
# ---------------------------------------------------------------------------


class TestOwnerBypass:
    def test_owner_passes_gate_without_is_admin_flag(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True, is_admin=False))

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/status")

        assert resp.status_code == 200, resp.text

    def test_admin_passes_gate(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_admin=True))

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/status")

        assert resp.status_code == 200, resp.text


class TestCatalogListAccess:
    """GET "" needs a login, and install_path goes to the owner only."""

    def test_401_with_no_session(self, http_client):
        c, db, app = http_client

        resp = c.get("/api/v1/emulator-items")

        assert resp.status_code == 401, resp.text

    @pytest.mark.parametrize("is_admin", [False, True])
    def test_install_path_is_sent_to_the_owner_only(self, http_client, monkeypatch, tmp_path, is_admin):
        from backend.api.routes import emulators

        binary = tmp_path / "emulator.exe"
        monkeypatch.setattr(emulators, "get_install_path", lambda slug: binary)
        c, db, app = http_client

        _set_active_user(app, _make_user(db, name="Owner", is_owner=True))
        owner_resp = c.get("/api/v1/emulator-items")
        _set_active_user(app, _make_user(db, name="Member", is_admin=is_admin))
        member_resp = c.get("/api/v1/emulator-items")

        assert owner_resp.status_code == 200, owner_resp.text
        assert member_resp.status_code == 200, member_resp.text
        owner_entries = owner_resp.json()
        assert owner_entries
        for entry in owner_entries:
            assert set(entry) == set(emulators.CatalogEntryResponse.model_fields)
            assert entry["install_path"] == str(binary)
        assert member_resp.json() == [{k: v for k, v in e.items() if k != "install_path"} for e in owner_entries]


# ---------------------------------------------------------------------------
# GET /{slug}/confirm-token, gated like the delete it issues a token for
# ---------------------------------------------------------------------------


class TestDeleteConfirmTokenGate:
    def test_401_with_no_session(self, http_client):
        c, db, app = http_client

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/confirm-token")

        assert resp.status_code == 401, resp.text
        assert "token" not in resp.json()

    def test_403_for_non_admin(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/confirm-token")

        assert resp.status_code == 403, resp.text
        assert "token" not in resp.json()

    @pytest.mark.parametrize("flags", [{"is_admin": True}, {"is_owner": True}])
    def test_permitted_user_gets_a_token(self, http_client, flags):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, **flags))

        resp = c.get(f"/api/v1/emulator-items/{REAL_SLUG}/confirm-token")

        assert resp.status_code == 200, resp.text
        assert resp.json()["token"]


# ---------------------------------------------------------------------------
# No permission dependency at all, reachable with no active user configured
# ---------------------------------------------------------------------------


class TestUngatedRoutes:
    def test_attribution_reachable_with_no_active_user(self, http_client):
        c, db, app = http_client

        resp = c.get("/api/v1/emulator-items/attribution")

        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# PATCH /{slug}/sandbox refuses to turn on a container that launches ignore
# (86Box descriptor floor, Project64 exclusion), and the list shows what a
# launch resolves rather than the raw settings row.
# ---------------------------------------------------------------------------


class TestSandboxPatchIgnoredContainer:
    @pytest.mark.parametrize(
        "slug,enabled,status",
        [
            ("86box", True, 422),
            ("project64", True, 422),
            ("86box", False, 200),
            ("project64", False, 200),
            ("duckstation", True, 200),
        ],
    )
    def test_only_a_setting_that_is_not_ignored_is_written(self, http_client, monkeypatch, slug, enabled, status):
        from backend.api.routes import emulators

        written: list = []
        monkeypatch.setattr(emulators._settings, "set_flag", lambda key, value: written.append((key, value)))
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.patch(f"/api/v1/emulator-items/{slug}/sandbox", json={"container_enabled": enabled})

        assert resp.status_code == status, resp.text
        assert written == ([(f"sandbox_{slug}_container_enabled", enabled)] if status == 200 else [])


class TestCatalogListEffectiveSandbox:
    def test_list_shows_what_a_launch_resolves(self, http_client, monkeypatch):
        from backend.api.routes import emulators

        rows = {
            "sandbox_86box_container_enabled": True,  # descriptor floor, ignored
            "sandbox_86box_skip_cpu_limit": True,  # descriptor floor, ignored
            "sandbox_project64_container_enabled": True,  # excluded, ignored
            "sandbox_duckstation_container_enabled": False,  # takes effect
        }
        monkeypatch.setattr(emulators._settings, "get", lambda key, default=None: rows.get(key, default))
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))

        entries = {e["slug"]: e for e in c.get("/api/v1/emulator-items").json()}

        expected = {"86box": False, "project64": False, "duckstation": False, "pcsx2": True}
        assert {slug: entries[slug]["container_enabled"] for slug in expected} == expected
        assert entries["86box"]["skip_cpu_limit"] is False
        assert entries["project64"]["skip_memory_limit"] is True


class TestSandboxPatchOwnerOnly:
    @pytest.mark.parametrize("flags,status", [({"is_admin": True}, 403), ({"is_owner": True}, 200)])
    def test_only_the_owner_writes_a_sandbox_setting(self, http_client, monkeypatch, flags, status):
        from backend.api.routes import emulators

        written: list = []
        monkeypatch.setattr(emulators._settings, "set_flag", lambda key, value: written.append((key, value)))
        c, db, app = http_client
        _set_active_user(app, _make_user(db, **flags))

        resp = c.patch(f"/api/v1/emulator-items/{REAL_SLUG}/sandbox", json={"skip_cpu_limit": True})

        assert resp.status_code == status, resp.text
        assert written == ([(f"sandbox_{REAL_SLUG}_skip_cpu_limit", True)] if status == 200 else [])
