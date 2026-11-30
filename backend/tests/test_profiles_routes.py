"""Route-level (TestClient/HTTP) tests for backend/api/routes/profiles.py.

Covers:

    - can_manage_game gating (403) on create/update/delete
    - GET routes require only an active user (no permission flag), and 404
      on an unknown slug
    - POST "" 409s on a slug collision
    - DELETE /{slug} 403s a bundled profile, regardless of can_manage_game
    - update renames trigger a fresh unique_slug (name change updates slug)
    - only an owner or admin may change container_enabled, or add or change a
      launch line that uses an admin-only DOS command

In-memory SQLModel SQLite + StaticPool + get_active_user/get_db dependency
overrides, as in the other *_routes test files.
"""

import pytest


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


def _make_profile(db, **overrides):
    from backend.models.profile import ProfileItem

    kwargs = dict(name="DOS Profile", slug="dos-profile", emulator_slug="dosbox-x", platform="dos")
    kwargs.update(overrides)
    profile = ProfileItem(**kwargs)
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


@pytest.fixture
def http_client(mem_db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import profiles
    from backend.core.database import get_db

    app = FastAPI()
    app.include_router(profiles.router)
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session, app


def _set_active_user(app, user):
    from backend.core.dependencies import get_active_user

    app.dependency_overrides[get_active_user] = lambda: user


# {0} is an admin-only command as written, {1} the same command upper-cased.
_BYPASS_FORMS = [
    "{0} c",
    "{1} c",
    "call {0}",
    "if exist x {0}",
    "@{1}",
    "{0}.com",
    "{1}.EXE",
    "Z:\\{1}.COM",
    "z:{0}",
    '"{0}"',
    "{0},c",
    "{0}/x",
    *(f"echo{separator}{{0}}" for separator in "&|;><()@="),
]

# Shared with the game and app bundle route tests.
PRIVILEGED_DOS_LINES = [
    form.format(command, command.upper())
    for command in ("config", "start", "mount", "imgmount", "boot", "imgmake")
    for form in _BYPASS_FORMS
]
ORDINARY_DOS_LINES = ["cd \\doom", "doom.exe", "echo mounting", "type autoexec.bat", "restart.bat"]
STORED_DOS_LINES = ["mount c games", "cd \\doom"]
# STORED_DOS_LINES with a risky line added, or with either line edited into a new risky one.
RISKY_DOS_EDITS = [
    [*STORED_DOS_LINES, "boot a.img"],
    ["mount c other", "cd \\doom"],
    ["mount c games", "boot a.img"],
]

_NEW_PROFILE = {"name": "New Profile", "slug": "new-profile", "emulator_slug": "dosbox-x", "platform": "dos"}

_OWNER_AND_ADMIN = pytest.mark.parametrize(
    "flags", [{"is_owner": True}, {"is_admin": True, "can_manage_game": True}], ids=["owner", "admin"]
)


# ---------------------------------------------------------------------------
# can_manage_game gate
# ---------------------------------------------------------------------------


class TestCanManageGameGate:
    def test_create_403_for_non_editor(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_game=False))

        resp = c.post(
            "/api/v1/profile-items",
            json={"name": "New Profile", "slug": "new-profile", "emulator_slug": "dosbox-x", "platform": "dos"},
        )

        assert resp.status_code == 403, resp.text

    def test_update_403_for_non_editor(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db)
        _set_active_user(app, _make_user(db, can_manage_game=False))

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json={"notes": "hi"})

        assert resp.status_code == 403, resp.text

    def test_delete_403_for_non_editor(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db)
        _set_active_user(app, _make_user(db, can_manage_game=False))

        resp = c.delete(f"/api/v1/profile-items/{profile.slug}")

        assert resp.status_code == 403, resp.text

    def test_create_201_for_editor(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.post(
            "/api/v1/profile-items",
            json={"name": "New Profile", "slug": "new-profile", "emulator_slug": "dosbox-x", "platform": "dos"},
        )

        assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# GET routes, no permission flag, just an active user
# ---------------------------------------------------------------------------


class TestReadRoutes:
    def test_list_ok_with_plain_active_user(self, http_client):
        c, db, app = http_client
        _make_profile(db)
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/profile-items")

        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == 1

    def test_old_era_filter_param_is_rejected(self, http_client):
        c, db, app = http_client
        _make_profile(db)
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/profile-items", params={"era": "dos"})

        assert resp.status_code == 422
        assert "platform" in resp.json()["detail"]

    def test_get_404_for_unknown_slug(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/profile-items/does-not-exist")

        assert resp.status_code == 404, resp.text

    def test_get_items_404_for_unknown_slug(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/profile-items/does-not-exist/items")

        assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Slug collision
# ---------------------------------------------------------------------------


class TestSlugCollision:
    def test_create_409_on_slug_collision(self, http_client):
        c, db, app = http_client
        _make_profile(db, slug="dos-profile")
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.post(
            "/api/v1/profile-items",
            json={"name": "Another Name", "slug": "dos-profile", "emulator_slug": "dosbox-x", "platform": "dos"},
        )

        assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# is_bundled delete guard
# ---------------------------------------------------------------------------


class TestBundledDeleteGuard:
    def test_delete_403_for_bundled_profile_even_as_editor(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db, is_bundled=True)
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.delete(f"/api/v1/profile-items/{profile.slug}")

        assert resp.status_code == 403, resp.text

    def test_delete_204_for_non_bundled_profile_as_editor(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db, is_bundled=False)
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.delete(f"/api/v1/profile-items/{profile.slug}")

        assert resp.status_code == 204, resp.text


# ---------------------------------------------------------------------------
# Update renames trigger a fresh slug
# ---------------------------------------------------------------------------


class TestUpdateRename:
    def test_name_change_regenerates_slug(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db, name="Old Name", slug="old-name")
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json={"name": "Brand New Name"})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "Brand New Name"
        assert body["slug"] != "old-name"


# ---------------------------------------------------------------------------
# container_enabled: owner or admin only
# ---------------------------------------------------------------------------


class TestContainerOverrideGate:
    @pytest.mark.parametrize("stored, submitted", [(None, False), (None, True), (True, False), (False, None)])
    def test_editor_change_403_and_nothing_written(self, http_client, stored, submitted):
        c, db, app = http_client
        profile = _make_profile(db, container_enabled=stored)
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json={"container_enabled": submitted, "notes": "x"})

        assert resp.status_code == 403, resp.text
        db.refresh(profile)
        assert profile.container_enabled is stored
        assert profile.notes is None

    @pytest.mark.parametrize("stored", [None, True, False])
    def test_editor_may_resend_stored_value_with_other_edits(self, http_client, stored):
        c, db, app = http_client
        profile = _make_profile(db, container_enabled=stored)
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json={"container_enabled": stored, "notes": "x"})

        assert resp.status_code == 200, resp.text
        assert resp.json()["container_enabled"] is stored
        assert resp.json()["notes"] == "x"

    def test_editor_create_with_override_403_and_nothing_written(self, http_client):
        from backend.models.profile import ProfileItem

        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.post("/api/v1/profile-items", json={**_NEW_PROFILE, "container_enabled": False})

        assert resp.status_code == 403, resp.text
        assert db.query(ProfileItem).count() == 0

    @_OWNER_AND_ADMIN
    def test_owner_and_admin_can_set_and_change(self, http_client, flags):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, **flags))

        created = c.post("/api/v1/profile-items", json={**_NEW_PROFILE, "container_enabled": False})
        updated = c.patch("/api/v1/profile-items/new-profile", json={"container_enabled": True})

        assert created.status_code == 201, created.text
        assert created.json()["container_enabled"] is False
        assert updated.status_code == 200, updated.text
        assert updated.json()["container_enabled"] is True


# ---------------------------------------------------------------------------
# launch_commands: admin-only DOS commands
# ---------------------------------------------------------------------------


class TestProfileDosCommandGate:
    @pytest.mark.parametrize("line", PRIVILEGED_DOS_LINES)
    def test_editor_create_and_update_403_and_nothing_written(self, http_client, line):
        from backend.models.profile import ProfileItem

        c, db, app = http_client
        profile = _make_profile(db, launch_commands=["cd \\doom"])
        _set_active_user(app, _make_user(db, can_manage_game=True))
        edit = {"launch_commands": ["cd \\doom", line], "notes": "x"}

        created = c.post("/api/v1/profile-items", json={**_NEW_PROFILE, **edit})
        updated = c.patch(f"/api/v1/profile-items/{profile.slug}", json=edit)

        assert created.status_code == 403, created.text
        assert updated.status_code == 403, updated.text
        assert "owner or admin" in updated.json()["detail"]
        db.refresh(profile)
        assert profile.launch_commands == ["cd \\doom"]
        assert profile.notes is None
        assert db.query(ProfileItem).count() == 1

    def test_editor_keeps_stored_privileged_line(self, http_client):
        c, db, app = http_client
        profile = _make_profile(db, launch_commands=STORED_DOS_LINES)
        _set_active_user(app, _make_user(db, can_manage_game=True))
        edit = {"launch_commands": [" mount c games ", "doom.exe"], "notes": "x"}

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json=edit)

        assert resp.status_code == 200, resp.text
        assert (resp.json()["launch_commands"], resp.json()["notes"]) == (edit["launch_commands"], "x")

    @pytest.mark.parametrize("lines", RISKY_DOS_EDITS)
    def test_editor_risky_edit_to_stored_lines_403(self, http_client, lines):
        c, db, app = http_client
        profile = _make_profile(db, launch_commands=STORED_DOS_LINES)
        _set_active_user(app, _make_user(db, can_manage_game=True))

        resp = c.patch(f"/api/v1/profile-items/{profile.slug}", json={"launch_commands": lines})

        assert resp.status_code == 403, resp.text
        db.refresh(profile)
        assert profile.launch_commands == STORED_DOS_LINES

    def test_editor_saves_ordinary_lines(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_game=True))

        created = c.post("/api/v1/profile-items", json={**_NEW_PROFILE, "launch_commands": ORDINARY_DOS_LINES})
        updated = c.patch("/api/v1/profile-items/new-profile", json={"launch_commands": ORDINARY_DOS_LINES[::-1]})

        assert created.status_code == 201, created.text
        assert updated.status_code == 200, updated.text
        assert updated.json()["launch_commands"] == ORDINARY_DOS_LINES[::-1]

    @_OWNER_AND_ADMIN
    def test_owner_and_admin_save_privileged_lines(self, http_client, flags):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, **flags))

        created = c.post("/api/v1/profile-items", json={**_NEW_PROFILE, "launch_commands": PRIVILEGED_DOS_LINES})
        updated = c.patch("/api/v1/profile-items/new-profile", json={"launch_commands": PRIVILEGED_DOS_LINES[::-1]})

        assert created.status_code == 201, created.text
        assert updated.status_code == 200, updated.text
        assert updated.json()["launch_commands"] == PRIVILEGED_DOS_LINES[::-1]
