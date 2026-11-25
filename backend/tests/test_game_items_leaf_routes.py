"""Route-level (TestClient/HTTP) tests for the leaf routes in
backend/api/routes/game_items.py.

Scoped to what a capped sub-account may see or verify at HTTP;
test_game_items.py covers the _prepare_item service helper. Covers:

    - GET /game-item/{leaf_id} 404s (no leak) when the parent bundle is
      denied by either the manual MediaRestriction blocklist or the
      max_content_rating ceiling, mirroring the bundle-level deny pattern
    - GET /game-item/{leaf_id} succeeds for a leaf whose parent bundle the
      caller may see
    - owner bypasses both filters
    - POST /game-item/{leaf_id}/verify enforces the same parent-bundle
      visibility filter as GET, via _visible_leaf, before calling
      backend.service.games.items.reverify_library_leaf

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


def _make_game_bundle(db, **overrides):
    from backend.models.game import GameItemBundle

    kwargs = dict(title="Doom", file_path="/library/games/dos/doom", platform="dos", slug="doom")
    kwargs.update(overrides)
    bundle = GameItemBundle(**kwargs)
    db.add(bundle)
    db.commit()
    db.refresh(bundle)
    return bundle


def _make_leaf(db, bundle, **overrides):
    from backend.models.game import GameItem

    kwargs = dict(game_item_bundle_id=bundle.id, file_path="/library/games/dos/doom/doom.exe")
    kwargs.update(overrides)
    leaf = GameItem(**kwargs)
    db.add(leaf)
    db.commit()
    db.refresh(leaf)
    return leaf


def _restrict(db, user, bundle):
    from backend.models.media_restriction import MediaRestriction

    restriction = MediaRestriction(user_item_id=user.id, game_item_bundle_id=bundle.id)
    db.add(restriction)
    db.commit()


@pytest.fixture
def http_client(mem_db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import game_items
    from backend.core.database import get_db

    app = FastAPI()
    app.include_router(game_items.router)
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session, app


def _set_active_user(app, user):
    from backend.core.dependencies import get_active_user

    app.dependency_overrides[get_active_user] = lambda: user


# ---------------------------------------------------------------------------
# GET /game-item/{leaf_id}, leaf-level deny via the parent bundle's filter
# ---------------------------------------------------------------------------


class TestLeafVisibilityFilter:
    def test_manual_restriction_on_parent_bundle_404s_the_leaf(self, http_client):
        c, db, app = http_client
        user = _make_user(db)
        bundle = _make_game_bundle(db)
        leaf = _make_leaf(db, bundle)
        _restrict(db, user, bundle)
        _set_active_user(app, user)

        resp = c.get(f"/api/v1/game-item/{leaf.id}")

        assert resp.status_code == 404, resp.text

    def test_max_content_rating_ceiling_404s_the_leaf(self, http_client):
        c, db, app = http_client
        user = _make_user(db, max_content_rating="E")
        bundle = _make_game_bundle(db, content_rating="M")
        leaf = _make_leaf(db, bundle)
        _set_active_user(app, user)

        resp = c.get(f"/api/v1/game-item/{leaf.id}")

        assert resp.status_code == 404, resp.text

    def test_visible_leaf_is_returned(self, http_client):
        c, db, app = http_client
        user = _make_user(db)
        bundle = _make_game_bundle(db)
        leaf = _make_leaf(db, bundle)
        _set_active_user(app, user)

        resp = c.get(f"/api/v1/game-item/{leaf.id}")

        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == leaf.id

    def test_owner_bypasses_both_filters(self, http_client):
        c, db, app = http_client
        owner = _make_user(db, is_owner=True, max_content_rating="E")
        bundle = _make_game_bundle(db, content_rating="M")
        leaf = _make_leaf(db, bundle)
        _set_active_user(app, owner)

        resp = c.get(f"/api/v1/game-item/{leaf.id}")

        assert resp.status_code == 200, resp.text

    def test_404_for_nonexistent_leaf(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db))

        resp = c.get("/api/v1/game-item/999999")

        assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# POST /game-item/{leaf_id}/verify, same parent-bundle visibility filter as GET
# ---------------------------------------------------------------------------


class TestVerifyLeafVisibilityFilter:
    def test_max_content_rating_ceiling_404s_verify_even_for_a_can_manage_game_user(self, http_client):
        c, db, app = http_client
        user = _make_user(db, can_manage_game=True, max_content_rating="E")
        bundle = _make_game_bundle(db, content_rating="M")
        leaf = _make_leaf(db, bundle)
        _set_active_user(app, user)

        resp = c.post(f"/api/v1/game-item/{leaf.id}/verify")

        assert resp.status_code == 404, resp.text

    def test_manual_restriction_on_parent_bundle_404s_verify(self, http_client):
        c, db, app = http_client
        user = _make_user(db, can_manage_game=True)
        bundle = _make_game_bundle(db)
        leaf = _make_leaf(db, bundle)
        _restrict(db, user, bundle)
        _set_active_user(app, user)

        resp = c.post(f"/api/v1/game-item/{leaf.id}/verify")

        assert resp.status_code == 404, resp.text

    def test_visible_leaf_can_still_be_verified(self, http_client, tmp_path):
        c, db, app = http_client
        real_file = tmp_path / "doom.exe"
        real_file.write_bytes(b"fake executable contents")
        user = _make_user(db, can_manage_game=True)
        bundle = _make_game_bundle(db)
        leaf = _make_leaf(db, bundle, file_path=str(real_file))
        _set_active_user(app, user)

        resp = c.post(f"/api/v1/game-item/{leaf.id}/verify")

        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == leaf.id

    def test_403_for_non_editor_before_visibility_is_even_checked(self, http_client):
        c, db, app = http_client
        user = _make_user(db, can_manage_game=False)
        bundle = _make_game_bundle(db)
        leaf = _make_leaf(db, bundle)
        _set_active_user(app, user)

        resp = c.post(f"/api/v1/game-item/{leaf.id}/verify")

        assert resp.status_code == 403, resp.text


# PATCH /game-item/{leaf_id}: unset vs null, and cover_art_path confinement


@pytest.fixture
def library(tmp_path, monkeypatch):
    root = tmp_path / "library"
    (root / "media").mkdir(parents=True)

    import backend.core.settings as core_settings
    from backend.service.utils import settings as settings_mod

    monkeypatch.setattr(
        settings_mod,
        "get",
        lambda key, default=None: str(root) if key == "LIBRARY_PATH" else default,
    )
    monkeypatch.setattr(core_settings, "get_settings", lambda: settings_mod)
    return root


class TestLeafPatchCover:
    def _owner_and_leaf(self, http_client, **leaf_fields):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        leaf = _make_leaf(db, _make_game_bundle(db), **leaf_fields)
        return c, db, leaf

    def test_cover_inside_the_library_is_saved(self, http_client, library):
        cover = library / "media" / "cover.png"
        cover.write_bytes(b"png")
        c, _, leaf = self._owner_and_leaf(http_client)

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(cover)})

        assert resp.status_code == 200, resp.text
        assert resp.json()["cover_art_url"] == "/media/media/cover.png"

    def test_cover_outside_the_library_is_422_and_not_saved(self, http_client, library, tmp_path):
        outside = tmp_path / "elsewhere" / "cover.png"
        outside.parent.mkdir()
        outside.write_bytes(b"png")
        c, db, leaf = self._owner_and_leaf(http_client)

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(outside)})

        assert resp.status_code == 422, resp.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None

    def test_every_rejection_is_the_same_422_and_names_no_path(self, http_client, library, tmp_path):
        outside = tmp_path / "elsewhere.png"
        outside.write_bytes(b"png")
        not_image = library / "media" / "notes.txt"
        not_image.write_text("x")
        c, _, leaf = self._owner_and_leaf(http_client)
        paths = (outside, tmp_path / "gone.png", library / "media" / "gone.png", not_image, "bad\x00name.png")

        responses = [c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(p)}) for p in paths]

        assert {(r.status_code, r.text) for r in responses} == {
            (422, '{"detail":"This file cannot be used as cover art."}')
        }

    def test_blank_library_path_fails_closed(self, http_client, library, monkeypatch):
        from backend.service.utils import settings as settings_mod

        cover = library / "media" / "cover.png"
        cover.write_bytes(b"png")
        c, _, leaf = self._owner_and_leaf(http_client)
        monkeypatch.setattr(settings_mod, "get", lambda key, default=None: default)
        monkeypatch.chdir(library)

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(cover)})

        assert resp.status_code == 422, resp.text

    def test_a_hidden_items_image_answers_like_a_missing_one(self, http_client, library):
        hidden_cover = (library / "media" / "hidden.png").resolve()
        hidden_cover.write_bytes(b"png")
        c, db, app = http_client
        user = _make_user(db, can_manage_game=True)
        _set_active_user(app, user)
        hidden = _make_game_bundle(db, slug="hidden")
        _make_leaf(db, hidden, cover_art_path=str(hidden_cover))
        _restrict(db, user, hidden)
        leaf = _make_leaf(db, _make_game_bundle(db, slug="seen"))

        a = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(hidden_cover)})
        b = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(library / "media" / "gone.png")})

        assert a.status_code == b.status_code == 422
        assert a.text == b.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None

    def test_a_visible_items_image_is_accepted(self, http_client, library):
        cover = (library / "media" / "seen.png").resolve()
        cover.write_bytes(b"png")
        c, db, app = http_client
        _set_active_user(app, _make_user(db, can_manage_game=True))
        _make_leaf(db, _make_game_bundle(db, slug="source"), cover_art_path=str(cover))
        leaf = _make_leaf(db, _make_game_bundle(db, slug="target"))

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": str(cover)})

        assert resp.status_code == 200, resp.text

    def test_explicit_null_clears_cover_and_executable_but_keeps_the_file(self, http_client, library):
        cover = library / "media" / "cover.png"
        cover.write_bytes(b"png")
        c, db, leaf = self._owner_and_leaf(
            http_client,
            cover_art_path=str(cover),
            executable_path=str(library / "game.exe"),
        )

        resp = c.patch(
            f"/api/v1/game-item/{leaf.id}",
            json={"cover_art_path": None, "executable_path": None},
        )

        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None
        assert leaf.executable_path is None
        assert cover.read_bytes() == b"png"

    def test_omitted_fields_are_left_alone(self, http_client, library):
        cover = library / "media" / "cover.png"
        cover.write_bytes(b"png")
        c, db, leaf = self._owner_and_leaf(
            http_client,
            cover_art_path=str(cover),
            executable_path=str(library / "game.exe"),
        )

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"cover_art_path": None})

        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.cover_art_path is None
        assert leaf.executable_path == str(library / "game.exe")

    def test_existing_cover_outside_the_library_survives_an_unrelated_patch(self, http_client, library, tmp_path):
        stored = str(tmp_path / "old" / "cover.png")
        c, db, leaf = self._owner_and_leaf(http_client, cover_art_path=stored)

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={})

        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.cover_art_path == stored


@pytest.fixture
def games_root(tmp_path, monkeypatch):
    root = tmp_path / "library" / "software"
    (root / "games").mkdir(parents=True)

    import backend.core.settings as core_settings

    class _Settings:
        def get(self, key, default=None):
            return str(root) if key == "SOFTWARE_PATH" else default

        def get_env_var(self, key):
            return str(root) if key == "SOFTWARE_PATH" else ""

    monkeypatch.setattr(core_settings, "get_settings", lambda: _Settings())
    return root / "games"


class TestLeafPatchExecutablePath:
    def test_unset_software_path_fails_closed_with_503_for_any_path(self, http_client, library, tmp_path):
        existing = tmp_path / "elsewhere" / "evil.exe"
        existing.parent.mkdir()
        existing.write_bytes(b"MZ")
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        leaf = _make_leaf(db, _make_game_bundle(db))

        for path in (existing, tmp_path / "elsewhere" / "missing.exe"):
            resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"executable_path": str(path)})
            assert resp.status_code == 503, resp.text
            assert resp.json()["detail"] == "SOFTWARE_PATH is not configured."
        db.refresh(leaf)
        assert leaf.executable_path is None

    def _owner_and_leaf(self, http_client):
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        return c, db, _make_leaf(db, _make_game_bundle(db))

    def _patch(self, c, leaf, path):
        return c.patch(f"/api/v1/game-item/{leaf.id}", json={"executable_path": str(path)})

    def test_outside_path_gives_the_same_answer_whether_or_not_it_exists(self, http_client, games_root, tmp_path):
        existing = tmp_path / "elsewhere" / "evil.exe"
        existing.parent.mkdir()
        existing.write_bytes(b"MZ")
        missing = tmp_path / "elsewhere" / "missing.exe"
        c, db, leaf = self._owner_and_leaf(http_client)

        a = self._patch(c, leaf, existing)
        b = self._patch(c, leaf, missing)

        assert a.status_code == b.status_code == 422
        assert a.json() == b.json()
        assert str(tmp_path) not in a.text
        db.refresh(leaf)
        assert leaf.executable_path is None

    def test_existing_path_inside_the_games_library_is_saved(self, http_client, games_root):
        exe = games_root / "doom" / "doom.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ")
        c, db, leaf = self._owner_and_leaf(http_client)

        resp = self._patch(c, leaf, exe)

        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.executable_path == str(exe.resolve())

    def test_missing_path_inside_the_games_library_is_400_and_names_no_path(self, http_client, games_root):
        c, db, leaf = self._owner_and_leaf(http_client)

        resp = self._patch(c, leaf, games_root / "doom" / "missing.exe")

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "executable_path is not a usable file."
        db.refresh(leaf)
        assert leaf.executable_path is None

    def test_missing_folder_and_hidden_owned_file_inside_the_library_answer_alike(self, http_client, games_root):
        hidden_file = games_root / "secret.exe"
        hidden_file.write_bytes(b"MZ")
        hidden_file = hidden_file.resolve()
        folder = games_root / "folder"
        folder.mkdir()
        c, db, app = http_client
        user = _make_user(db, can_manage_game=True)
        _set_active_user(app, user)
        hidden = _make_game_bundle(db, slug="hidden")
        _make_leaf(db, hidden, cover_art_path=str(hidden_file))
        _restrict(db, user, hidden)
        leaf = _make_leaf(db, _make_game_bundle(db, slug="seen"))

        responses = [self._patch(c, leaf, p) for p in (games_root / "missing.exe", folder, hidden_file)]

        assert {r.status_code for r in responses} == {400}
        assert len({r.text for r in responses}) == 1
        assert "secret" not in responses[2].text
        db.refresh(leaf)
        assert leaf.executable_path is None

    def test_the_owner_may_point_at_a_file_hidden_from_others(self, http_client, games_root):
        hidden_file = games_root / "secret.exe"
        hidden_file.write_bytes(b"MZ")
        hidden_file = hidden_file.resolve()
        c, db, app = http_client
        _set_active_user(app, _make_user(db, is_owner=True))
        hidden = _make_game_bundle(db, slug="hidden")
        _make_leaf(db, hidden, cover_art_path=str(hidden_file))
        _restrict(db, _make_user(db, name="Other"), hidden)
        leaf = _make_leaf(db, _make_game_bundle(db, slug="seen"))

        resp = self._patch(c, leaf, hidden_file)

        assert resp.status_code == 200, resp.text
        db.refresh(leaf)
        assert leaf.executable_path == str(hidden_file)

    def test_unparseable_path_is_a_generic_400(self, http_client, games_root):
        c, _, leaf = self._owner_and_leaf(http_client)

        resp = c.patch(f"/api/v1/game-item/{leaf.id}", json={"executable_path": "bad\x00name.exe"})

        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "executable_path is not a valid path."
