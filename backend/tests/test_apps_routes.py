"""Route-level (TestClient/HTTP) tests for backend/api/routes/apps.py
(9 routes, mounted at /api/v1/app-item*).

AppItemBundle has no content_rating/max_content_rating, so the manual
MediaRestriction blocklist is the whole parental-control surface here.

    - can_manage_app gating on create/update/delete/confirm-delete
    - the blocklist 404s a restricted app on GET /app-item-bundle/{id} and
      excludes it from GET /app-items
    - owner bypasses both the permission gate and the blocklist filter
    - leaf-level (/app-item/{id}) visibility inherits the parent bundle's
      blocklist filter via _visible_leaf
    - PATCH /app-item-bundle/{id} admin-only DOS launch commands

In-memory SQLModel SQLite + StaticPool + get_active_user/get_db dependency
overrides, as in test_drives_routes.py.
"""

import pytest

from backend.tests.test_normalise_path import app_root, protected_target  # noqa: F401, shared fixtures
from backend.tests.test_profiles_routes import (
    ORDINARY_DOS_LINES,
    PRIVILEGED_DOS_LINES,
    RISKY_DOS_EDITS,
    STORED_DOS_LINES,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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


def _make_app_bundle(db, **overrides):
    from backend.models.app import AppItemBundle

    kwargs = dict(title="Notepad++", platform="winxp")
    kwargs.update(overrides)
    bundle = AppItemBundle(**kwargs)
    db.add(bundle)
    db.commit()
    db.refresh(bundle)
    return bundle


def _make_app_item(db, bundle, **overrides):
    from backend.models.app import AppItem

    kwargs = dict(app_item_bundle_id=bundle.id, file_path="/library/apps/winxp/notepad/notepad.exe")
    kwargs.update(overrides)
    item = AppItem(**kwargs)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _restrict(db, user, bundle):
    from backend.models.media_restriction import MediaRestriction

    restriction = MediaRestriction(user_item_id=user.id, app_item_bundle_id=bundle.id)
    db.add(restriction)
    db.commit()


@pytest.fixture
def http_client(mem_db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import apps
    from backend.core.database import get_db

    app = FastAPI()
    app.include_router(apps.router)
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session, app


def _set_active_user(app, user):
    from backend.core.dependencies import get_active_user

    app.dependency_overrides[get_active_user] = lambda: user


# PATCH /app-item/{id}: unset vs null, fail-closed containment


@pytest.fixture
def app_library(tmp_path, monkeypatch):
    """SOFTWARE_PATH and LIBRARY_PATH under tmp_path, so tmp_path files are
    inside the permitted roots."""
    import backend.core.settings as core_settings

    root = tmp_path / "library"
    (root / "software").mkdir(parents=True)

    class _Settings:
        def get(self, key, default=None):
            return {"SOFTWARE_PATH": str(root / "software"), "LIBRARY_PATH": str(root)}.get(key, default)

    monkeypatch.setattr(core_settings, "get_settings", lambda: _Settings())
    from backend.service.utils import settings as settings_mod

    monkeypatch.setattr(settings_mod, "get", _Settings().get)
    return root


class TestAppLeafPatch:
    def _owner_and_leaf(self, http_client, **leaf_fields):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True, can_manage_app=True))
        return c, db, _make_app_item(db, _make_app_bundle(db), **leaf_fields)

    def test_explicit_null_clears_cover_and_executable_and_omitted_fields_stay(self, http_client, app_library):
        cover = app_library / "cover.png"
        cover.write_bytes(b"png")
        c, db, leaf = self._owner_and_leaf(
            http_client,
            cover_art_path=str(cover),
            executable_path=str(app_library / "app.exe"),
        )

        resp = c.patch(f"/api/v1/app-item/{leaf.id}", json={"cover_art_path": None})
        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None
        assert leaf.executable_path == str(app_library / "app.exe")

        resp = c.patch(f"/api/v1/app-item/{leaf.id}", json={"executable_path": None})
        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.executable_path is None
        assert cover.read_bytes() == b"png"

    def test_unset_software_path_fails_closed_with_503(self, http_client, tmp_path, monkeypatch):
        import backend.core.settings as core_settings

        class _Unset:
            def get(self, key, default=None):
                return default

        monkeypatch.setattr(core_settings, "get_settings", lambda: _Unset())
        exe = tmp_path / "app.exe"
        exe.write_bytes(b"MZ")
        c, db, leaf = self._owner_and_leaf(http_client)

        resp = c.patch(f"/api/v1/app-item/{leaf.id}", json={"executable_path": str(exe)})

        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"] == "SOFTWARE_PATH is not configured."
        db.refresh(leaf)
        assert leaf.executable_path is None

    def test_cover_cannot_point_at_a_hidden_apps_image(self, http_client, app_library):
        from backend.models.media_restriction import MediaRestriction

        hidden_cover = (app_library / "hidden.png").resolve()
        hidden_cover.write_bytes(b"png")
        c, db, app = http_client
        user = _make_user(db, can_manage_app=True)
        _set_active_user(app, user)
        hidden = _make_app_bundle(db, slug="hidden")
        _make_app_item(db, hidden, cover_art_path=str(hidden_cover))
        db.add(MediaRestriction(user_item_id=user.id, app_item_bundle_id=hidden.id))
        db.commit()
        leaf = _make_app_item(db, _make_app_bundle(db, slug="seen"))

        a = c.patch(f"/api/v1/app-item/{leaf.id}", json={"cover_art_path": str(hidden_cover)})
        b = c.patch(f"/api/v1/app-item/{leaf.id}", json={"cover_art_path": str(app_library / "gone.png")})

        assert a.status_code == b.status_code == 422
        assert a.text == b.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None

    def test_path_errors_are_generic_and_never_echo_the_path(self, http_client, app_library):
        c, db, leaf = self._owner_and_leaf(http_client)
        missing = app_library / "software" / "missing.exe"

        resp = c.patch(f"/api/v1/app-item/{leaf.id}", json={"executable_path": str(missing)})

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "executable_path is not a usable file."
        assert str(app_library) not in resp.text


class TestAppCreateFromHiddenPath:
    def _hidden_image(self, db, app_library, viewer):
        hidden_image = (app_library / "hidden.exe").resolve()
        hidden_image.write_bytes(b"MZ")
        hidden = _make_app_bundle(db, slug="hidden")
        _make_app_item(db, hidden, cover_art_path=str(hidden_image))
        _restrict(db, viewer, hidden)
        return hidden_image

    def test_a_capped_user_cannot_adopt_a_path_owned_by_a_hidden_row(self, http_client, app_library):
        from backend.models.app import AppItemBundle

        c, db, app = http_client
        user = _make_user(db, can_manage_app=True)
        _set_active_user(app, user)
        hidden_image = self._hidden_image(db, app_library, user)
        before = db.query(AppItemBundle).count()

        resp = c.post("/api/v1/app-items", json={"title": "Mine", "file_path": str(hidden_image), "platform": "winxp"})

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == "This path cannot be used."
        assert str(app_library) not in resp.text
        assert db.query(AppItemBundle).count() == before

    def test_the_owner_may_adopt_it(self, http_client, app_library):
        c, db, app = http_client
        hidden_image = self._hidden_image(db, app_library, _make_user(db, name="Other"))
        _set_active_user(app, _make_user(db, is_owner=True))

        resp = c.post("/api/v1/app-items", json={"title": "Mine", "file_path": str(hidden_image), "platform": "winxp"})

        assert resp.status_code == 201, resp.text

    def test_a_path_no_row_owns_behaves_as_before(self, http_client, app_library):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_app=True))
        unowned = app_library / "unowned.exe"
        unowned.write_bytes(b"MZ")

        resp = c.post("/api/v1/app-items", json={"title": "Mine", "file_path": str(unowned), "platform": "winxp"})

        assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# can_manage_app gating
# ---------------------------------------------------------------------------


class TestAppOwnedPaths:
    def _owner(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        return c, db

    def _assert_create_refused(self, c, db, path):
        from backend.models.app import AppItemBundle

        resp = c.post("/api/v1/app-items", json={"title": "Mine", "file_path": path, "platform": "winxp"})

        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": "This path cannot be used."}
        assert db.query(AppItemBundle).count() == 0

    def test_create_refuses_an_app_owned_path(self, http_client, protected_target):  # noqa: F811
        self._assert_create_refused(*self._owner(http_client), protected_target)

    def test_create_refuses_a_folder_holding_the_app(self, http_client, app_root):  # noqa: F811
        self._assert_create_refused(*self._owner(http_client), str(app_root))

    def test_executable_path_edit_refuses_an_app_owned_path(
        self,
        http_client,
        app_library,
        protected_target,  # noqa: F811
    ):
        c, db = self._owner(http_client)
        item = _make_app_item(db, _make_app_bundle(db))

        resp = c.patch(f"/api/v1/app-item/{item.id}", json={"executable_path": protected_target})

        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": "This path cannot be used."}
        db.refresh(item)
        assert item.executable_path is None


class TestCanManageAppGate:
    def test_create_403_for_non_editor(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.post(
            "/api/v1/app-items", json={"title": "New App", "file_path": "/library/apps/x", "platform": "winxp"}
        )

        assert resp.status_code == 403, resp.text

    def test_update_403_for_non_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.patch(f"/api/v1/app-item-bundle/{bundle.id}", json={"title": "Renamed"})

        assert resp.status_code == 403, resp.text

    def test_confirm_delete_403_for_non_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.post(f"/api/v1/app-item-bundle/{bundle.id}/confirm-delete")

        assert resp.status_code == 403, resp.text

    def test_delete_403_for_non_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.delete(f"/api/v1/app-item-bundle/{bundle.id}?confirmation_token=garbage")

        assert resp.status_code == 403, resp.text

    def test_update_leaf_403_for_non_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        item = _make_app_item(db, bundle)
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.patch(f"/api/v1/app-item/{item.id}", json={})

        assert resp.status_code == 403, resp.text

    def test_delete_leaf_403_for_non_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        item = _make_app_item(db, bundle)
        _set_active_user(app, _make_user(db, can_manage_app=False))

        resp = c.delete(f"/api/v1/app-item/{item.id}")

        assert resp.status_code == 403, resp.text

    def test_confirm_delete_200_for_editor(self, http_client):
        c, db, app = http_client
        bundle = _make_app_bundle(db)
        _set_active_user(app, _make_user(db, can_manage_app=True))

        resp = c.post(f"/api/v1/app-item-bundle/{bundle.id}/confirm-delete")

        assert resp.status_code == 200, resp.text
        assert "confirmation_token" in resp.json()


# ---------------------------------------------------------------------------
# Manual blocklist (MediaRestriction), the Apps parental-control surface
# ---------------------------------------------------------------------------


class TestBlocklistFiltering:
    def test_restricted_bundle_404s_on_detail(self, http_client):
        c, db, app = http_client
        user = _make_user(db)
        bundle = _make_app_bundle(db)
        _restrict(db, user, bundle)
        _set_active_user(app, user)

        resp = c.get(f"/api/v1/app-item-bundle/{bundle.id}")

        assert resp.status_code == 404, resp.text

    def test_restricted_bundle_excluded_from_list(self, http_client):
        c, db, app = http_client
        user = _make_user(db)
        visible = _make_app_bundle(db, title="Visible App")
        restricted = _make_app_bundle(db, title="Restricted App")
        _restrict(db, user, restricted)
        _set_active_user(app, user)

        resp = c.get("/api/v1/app-items")

        assert resp.status_code == 200, resp.text
        titles = {row["title"] for row in resp.json()["items"]}
        assert titles == {visible.title}

    def test_old_era_filter_param_is_rejected(self, http_client):
        c, db, app = http_client
        _make_app_bundle(db, title="Visible App")
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/app-items", params={"era": "dos"})

        assert resp.status_code == 422
        assert "platform" in resp.json()["detail"]

    def test_restricted_leaf_404s_via_parent_bundle_filter(self, http_client):
        c, db, app = http_client
        user = _make_user(db)
        bundle = _make_app_bundle(db)
        item = _make_app_item(db, bundle)
        _restrict(db, user, bundle)
        _set_active_user(app, user)

        resp = c.get(f"/api/v1/app-item/{item.id}")

        assert resp.status_code == 404, resp.text

    def test_owner_bypasses_blocklist(self, http_client):
        c, db, app = http_client
        owner = _make_user(db, is_owner=True)
        bundle = _make_app_bundle(db)
        # Restriction row targets a different (non-owner) user; irrelevant
        # here since the owner check short-circuits before any filter.
        other = _make_user(db, name="other")
        _restrict(db, other, bundle)
        _set_active_user(app, owner)

        resp = c.get(f"/api/v1/app-item-bundle/{bundle.id}")

        assert resp.status_code == 200, resp.text


# PATCH /app-item-bundle/{id}: admin-only DOS commands


class TestAppPatchDosCommands:
    def _patch(self, http_client, flags, body, stored=None):
        c, db, app = http_client
        bundle = _make_app_bundle(db, platform="dos", launch_commands=stored)
        _set_active_user(app, _make_user(db, **flags))
        resp = c.patch(f"/api/v1/app-item-bundle/{bundle.id}", json=body)
        db.refresh(bundle)
        return resp, bundle

    @pytest.mark.parametrize("line", PRIVILEGED_DOS_LINES)
    def test_editor_403_and_nothing_written(self, http_client, line):
        resp, bundle = self._patch(
            http_client, {"can_manage_app": True}, {"title": "Changed", "launch_commands": ["cd \\doom", line]}
        )

        assert resp.status_code == 403, resp.text
        assert "owner or admin" in resp.json()["detail"]
        assert (bundle.title, bundle.launch_commands) == ("Notepad++", None)

    def test_editor_keeps_stored_privileged_line(self, http_client):
        body = {"title": "Changed", "launch_commands": STORED_DOS_LINES}
        resp, bundle = self._patch(http_client, {"can_manage_app": True}, body, stored=STORED_DOS_LINES)

        assert resp.status_code == 200, resp.text
        assert (bundle.title, bundle.launch_commands) == ("Changed", STORED_DOS_LINES)

    @pytest.mark.parametrize("lines", RISKY_DOS_EDITS)
    def test_editor_risky_edit_to_stored_lines_403(self, http_client, lines):
        body = {"launch_commands": lines}
        resp, bundle = self._patch(http_client, {"can_manage_app": True}, body, stored=STORED_DOS_LINES)

        assert resp.status_code == 403, resp.text
        assert bundle.launch_commands == STORED_DOS_LINES

    def test_editor_saves_ordinary_lines(self, http_client):
        resp, bundle = self._patch(http_client, {"can_manage_app": True}, {"launch_commands": ORDINARY_DOS_LINES})

        assert resp.status_code == 200, resp.text
        assert bundle.launch_commands == ORDINARY_DOS_LINES

    @pytest.mark.parametrize(
        "flags", [{"is_owner": True}, {"is_admin": True, "can_manage_app": True}], ids=["owner", "admin"]
    )
    def test_owner_and_admin_save_privileged_lines(self, http_client, flags):
        resp, bundle = self._patch(http_client, flags, {"launch_commands": PRIVILEGED_DOS_LINES})

        assert resp.status_code == 200, resp.text
        assert bundle.launch_commands == PRIVILEGED_DOS_LINES


# Linking a sandbox-off profile: owner or admin only


class TestAppLinkSandboxOffProfile:
    def _link(self, http_client, flags, container_enabled):
        from backend.tests.test_game_item_bundles_routes import _make_dos_profile

        c, db, app = http_client
        profile = _make_dos_profile(db, container_enabled)
        bundle = _make_app_bundle(db, platform="dos")
        _set_active_user(app, _make_user(db, **flags))
        resp = c.patch(f"/api/v1/app-item-bundle/{bundle.id}", json={"profile_item_id": profile.id})
        db.refresh(bundle)
        return resp, bundle, profile.id

    def test_editor_linking_sandbox_off_profile_is_403(self, http_client):
        resp, bundle, _ = self._link(http_client, {"can_manage_app": True}, False)

        assert resp.status_code == 403, resp.text
        assert "owner or admin" in resp.json()["detail"]
        assert bundle.profile_item_id is None

    @pytest.mark.parametrize(
        "flags, container_enabled",
        [
            ({"is_admin": True, "can_manage_app": True}, False),
            ({"is_owner": True}, False),
            ({"can_manage_app": True}, None),
            ({"can_manage_app": True}, True),
        ],
        ids=["admin-off", "owner-off", "editor-default", "editor-on"],
    )
    def test_admin_or_sandbox_not_off_links(self, http_client, flags, container_enabled):
        resp, bundle, profile_id = self._link(http_client, flags, container_enabled)

        assert resp.status_code == 200, resp.text
        assert bundle.profile_item_id == profile_id

    def test_editor_create_with_sandbox_off_profile_is_403(self, http_client):
        from backend.models.app import AppItemBundle
        from backend.tests.test_game_item_bundles_routes import _make_dos_profile

        c, db, app = http_client
        profile = _make_dos_profile(db, False)
        _set_active_user(app, _make_user(db, can_manage_app=True))

        body = {"title": "Edit", "file_path": "/library/apps/dos/edit/edit.exe", "profile_item_id": profile.id}
        resp = c.post("/api/v1/app-items", json=body)

        assert resp.status_code == 403, resp.text
        assert db.query(AppItemBundle).count() == 0
