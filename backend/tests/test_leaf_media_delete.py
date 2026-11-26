"""Game and app delete: what the shared leaf-media removal may touch
(file_cleanup.remove_leaf_media), delete token binding, visibility-aware
preview counts, commit-before-unlink, and the delete audit line.

Real files under tmp_path and a real in-memory database throughout.
"""

import pytest
from fastapi import HTTPException

USER_ID = 7


@pytest.fixture
def db():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine

    import backend.models  # noqa: F401, registers all table models

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def roots(tmp_path, monkeypatch):
    """SOFTWARE_PATH with its games, apps and media subtrees."""
    import backend.core.settings as core_settings
    import backend.service.utils.settings as utils_settings

    software = tmp_path.resolve() / "software"
    paths = {name: software / name for name in ("games", "apps", "media")}
    for path in paths.values():
        path.mkdir(parents=True)

    class _Settings:
        def get_env_var(self, key):
            return str(paths["media"]) if key == "MEDIA_PATH" else str(software)

        def get(self, key, default=None):
            return default

    monkeypatch.setattr(core_settings, "get_settings", lambda: _Settings())
    monkeypatch.setattr(
        utils_settings, "get", lambda key, default=None: str(tmp_path) if key == "LIBRARY_PATH" else default
    )
    return paths


def _file(path, data=b"data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _app(db, slug, *, file_path, folder_path=None, folder_owned=False, cover=None):
    from backend.models.app import AppItem, AppItemBundle

    bundle = AppItemBundle(title=slug, platform="ps1", slug=slug)
    db.add(bundle)
    db.commit()
    db.add(
        AppItem(
            app_item_bundle_id=bundle.id,
            file_path=str(file_path),
            folder_path=str(folder_path) if folder_path else None,
            folder_owned=folder_owned,
            cover_art_path=str(cover) if cover else None,
        )
    )
    db.commit()
    db.refresh(bundle)
    return bundle


def _game(db, slug, *, file_path, folder_path=None, folder_owned=False, cover=None):
    from backend.models.game import GameItem, GameItemBundle

    bundle = GameItemBundle(title=slug, platform="ps1", slug=slug)
    db.add(bundle)
    db.commit()
    db.add(
        GameItem(
            game_item_bundle_id=bundle.id,
            file_path=str(file_path),
            folder_path=str(folder_path) if folder_path else None,
            folder_owned=folder_owned,
            cover_art_path=str(cover) if cover else None,
        )
    )
    db.commit()
    db.refresh(bundle)
    return bundle


def _token(bundle, resource, *, user_id=USER_ID, delete_media=True):
    from backend.service.utils import confirmation_tokens

    bind = confirmation_tokens.delete_binding(user_id, delete_media, [leaf.id for leaf in bundle.items])
    return confirmation_tokens.issue(resource, bundle.id, bind=bind)


def _delete_app(db, bundle, *, token=None, user_id=USER_ID, delete_media=True, full=False):
    """The removed paths, or the service's (removed, skipped) pair when *full*."""
    from backend.service.apps.items import delete_app_item_bundle

    token = token or _token(bundle, "app_item_bundle")
    result = delete_app_item_bundle(bundle.id, token, db, user_id=user_id, delete_media=delete_media)
    return result if full else result[0]


def _delete_game(db, bundle, *, token=None, user_id=USER_ID, delete_media=True, full=False):
    from backend.service.games.items import delete_library_collection

    token = token or _token(bundle, "game")
    result = delete_library_collection(bundle.id, token, db, user_id=user_id, delete_media=delete_media)
    return result if full else result[0]


class TestAppDeleteConfinement:
    @pytest.mark.parametrize("domain", ["games", "media"])
    def test_cannot_unlink_a_file_under_another_root(self, db, roots, domain):
        victim = _file(roots[domain] / "other" / "keep.iso")
        bundle = _app(db, "tool", file_path=victim)

        assert _delete_app(db, bundle) == []
        assert victim.exists()

    @pytest.mark.parametrize("domain", ["games", "media"])
    def test_cannot_remove_an_owned_folder_under_another_root(self, db, roots, domain):
        folder = roots[domain] / "other"
        victim = _file(folder / "keep.iso")
        bundle = _app(db, "tool", file_path=victim, folder_path=folder, folder_owned=True)

        assert _delete_app(db, bundle) == []
        assert victim.exists()

    def test_cannot_unlink_a_file_another_row_still_uses(self, db, roots):
        shared = _file(roots["apps"] / "shared" / "setup.exe")
        first = _app(db, "first", file_path=shared)
        _app(db, "second", file_path=shared)

        assert _delete_app(db, first) == []
        assert shared.exists()

    def test_cannot_remove_a_folder_another_row_has_a_file_in(self, db, roots):
        folder = roots["apps"] / "suite"
        mine = _file(folder / "a.exe")
        theirs = _file(folder / "b.exe")
        first = _app(db, "first", file_path=mine, folder_path=folder, folder_owned=True)
        _app(db, "second", file_path=theirs)

        assert _delete_app(db, first) == []
        assert mine.exists()
        assert theirs.exists()

    def test_cannot_delete_the_root_itself(self, db, roots):
        bystander = _file(roots["apps"] / "other" / "x.exe")
        bundle = _app(db, "tool", file_path=bystander, folder_path=roots["apps"], folder_owned=True)

        assert _delete_app(db, bundle) == []
        assert roots["apps"].is_dir()
        assert bystander.exists()

    def test_removes_an_owned_folder_inside_the_apps_root(self, db, roots):
        folder = roots["apps"] / "mine"
        setup = _file(folder / "setup.exe")
        bundle = _app(db, "mine", file_path=setup, folder_path=folder, folder_owned=True)

        assert _delete_app(db, bundle) == [str(folder)]
        assert not folder.exists()


class TestSkippedFileCount:
    """The count of files a delete left on disk, returned with no paths."""

    def test_a_file_outside_the_root_is_counted(self, db, roots):
        victim = _file(roots["games"] / "other" / "keep.iso")
        bundle = _app(db, "tool", file_path=victim)

        assert _delete_app(db, bundle, full=True) == ([], 1)

    def test_a_file_another_row_still_uses_is_counted(self, db, roots):
        shared = _file(roots["apps"] / "shared" / "setup.exe")
        first = _app(db, "first", file_path=shared)
        _app(db, "second", file_path=shared)

        assert _delete_app(db, first, full=True) == ([], 1)

    def test_removed_files_are_not_counted(self, db, roots):
        folder = roots["apps"] / "mine"
        setup = _file(folder / "setup.exe")
        bundle = _app(db, "mine", file_path=setup, folder_path=folder, folder_owned=True)

        assert _delete_app(db, bundle, full=True) == ([str(folder)], 0)

    def test_nothing_is_counted_when_media_is_not_deleted(self, db, roots):
        victim = _file(roots["games"] / "other" / "keep.iso")
        bundle = _game(db, "doom", file_path=victim)

        assert _delete_game(
            db, bundle, token=_token(bundle, "game", delete_media=False), delete_media=False, full=True
        ) == ([], 0)

    def test_a_game_file_outside_the_root_is_counted(self, db, roots):
        victim = _file(roots["apps"] / "tool" / "setup.exe")
        bundle = _game(db, "doom", file_path=victim)

        assert _delete_game(db, bundle, full=True) == ([], 1)


class TestGameDeleteConfinement:
    def test_cannot_unlink_a_file_under_the_apps_root(self, db, roots):
        victim = _file(roots["apps"] / "tool" / "setup.exe")
        bundle = _game(db, "doom", file_path=victim)

        assert _delete_game(db, bundle) == []
        assert victim.exists()

    def test_removes_an_unowned_loose_file_inside_the_games_root_but_not_its_folder(self, db, roots):
        folder = roots["games"] / "loose"
        game_file = _file(folder / "doom.iso")
        bystander = _file(folder / "notes.txt")
        bundle = _game(db, "doom", file_path=game_file, folder_path=folder, folder_owned=False)

        assert _delete_game(db, bundle) == [str(game_file)]
        assert bystander.exists()


class TestFailedCommitKeepsFiles:
    @pytest.mark.parametrize("kind", ["app", "game"])
    def test_files_stay_when_the_commit_fails(self, db, roots, monkeypatch, kind):
        folder = roots["apps" if kind == "app" else "games"] / "mine"
        media = _file(folder / "x.bin")
        make, delete = (_app, _delete_app) if kind == "app" else (_game, _delete_game)
        bundle = make(db, "mine", file_path=media, folder_path=folder, folder_owned=True)
        token = _token(bundle, "app_item_bundle" if kind == "app" else "game")

        def _boom():
            raise RuntimeError("commit failed")

        monkeypatch.setattr(db, "commit", _boom)
        with pytest.raises(RuntimeError):
            delete(db, bundle, token=token)

        assert media.exists()


class TestDeleteTokenBinding:
    def _assert_rejected(self, db, bundle, **kwargs):
        from backend.models.app import AppItemBundle
        from backend.service.utils.confirmation_tokens import REJECTED_DETAIL

        with pytest.raises(HTTPException) as exc:
            _delete_app(db, bundle, **kwargs)

        assert exc.value.status_code == 400
        assert exc.value.detail == REJECTED_DETAIL
        assert db.get(AppItemBundle, bundle.id) is not None

    def test_fails_for_a_different_user(self, db, roots):
        bundle = _app(db, "tool", file_path=roots["apps"] / "tool" / "setup.exe")
        token = _token(bundle, "app_item_bundle", user_id=USER_ID)

        self._assert_rejected(db, bundle, token=token, user_id=USER_ID + 1)

    def test_fails_for_a_changed_delete_media_choice(self, db, roots):
        bundle = _app(db, "tool", file_path=roots["apps"] / "tool" / "setup.exe")
        token = _token(bundle, "app_item_bundle", delete_media=False)

        self._assert_rejected(db, bundle, token=token, delete_media=True)

    def test_fails_for_a_changed_item_set(self, db, roots):
        from backend.models.app import AppItem

        bundle = _app(db, "tool", file_path=roots["apps"] / "tool" / "setup.exe")
        token = _token(bundle, "app_item_bundle")
        db.add(AppItem(app_item_bundle_id=bundle.id, file_path=str(roots["apps"] / "tool" / "extra.exe")))
        db.commit()

        self._assert_rejected(db, bundle, token=token)

    def test_a_rejected_token_is_spent(self, db, roots):
        from backend.service.apps.items import delete_app_item_bundle

        bundle = _app(db, "tool", file_path=roots["apps"] / "tool" / "setup.exe")
        token = _token(bundle, "app_item_bundle", delete_media=False)

        self._assert_rejected(db, bundle, token=token, delete_media=True)
        with pytest.raises(HTTPException):
            delete_app_item_bundle(bundle.id, token, db, user_id=USER_ID, delete_media=False)


class TestPreviewCountsHideInvisibleRows:
    def test_counts_skip_hidden_rows_and_the_delete_still_clears_them(self, db, roots):
        from backend.models.app import AppItem
        from backend.models.game import GameItem
        from backend.models.media import MediaItem, MediaItemBundle
        from backend.models.media_restriction import MediaRestriction
        from backend.models.user import UserItem
        from backend.service.media.delete import delete_media_entity, delete_preview

        shot = _file(roots["media"] / "art" / "shot.jpg")
        art = MediaItemBundle(title="Art", media_kind="image", slug="art")
        db.add(art)
        db.flush()
        db.add(MediaItem(title="Art 0", media_kind="image", file_path=str(shot), media_item_bundle_id=art.id))
        db.commit()
        db.refresh(art)

        _game(db, "seen-game", file_path=roots["games"] / "a.iso", cover=shot)
        hidden_game = _game(db, "hidden-game", file_path=roots["games"] / "b.iso", cover=shot)
        _app(db, "seen-app", file_path=roots["apps"] / "a.exe", cover=shot)
        hidden_app = _app(db, "hidden-app", file_path=roots["apps"] / "b.exe", cover=shot)
        for slug in ("seen-media", "hidden-media"):
            other = MediaItemBundle(title=slug, media_kind="image", slug=slug, cover_art_path=str(shot))
            db.add(other)
            db.flush()
            db.add(
                MediaItem(
                    title=slug,
                    media_kind="image",
                    file_path=f"/media/{slug}.jpg",
                    cover_art_path=str(shot),
                    media_item_bundle_id=other.id,
                )
            )
        db.add(MediaRestriction(user_item_id=2, media_item_bundle_id=other.id))
        db.add(MediaRestriction(user_item_id=2, game_item_bundle_id=hidden_game.id))
        db.add(MediaRestriction(user_item_id=2, app_item_bundle_id=hidden_app.id))
        db.commit()
        viewer = UserItem(id=2, name="Teen", is_owner=False)
        owner = UserItem(id=1, name="Owner", is_owner=True)

        seen = delete_preview(db, viewer=viewer, bundle=art)
        everything = delete_preview(db, viewer=owner, bundle=art)

        assert (seen.game_cover_count, seen.app_cover_count, seen.media_cover_count) == (1, 1, 2)
        assert (everything.game_cover_count, everything.app_cover_count, everything.media_cover_count) == (2, 2, 4)

        delete_media_entity(db, bundle=art, delete_files=True)
        db.expire_all()

        assert not shot.exists()
        assert all(leaf.cover_art_path is None for leaf in db.query(GameItem))
        assert all(leaf.cover_art_path is None for leaf in db.query(AppItem))


class TestDeleteIsLogged:
    @pytest.fixture
    def client(self, db, roots):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from backend.api.routes import apps, game_item_bundles
        from backend.core.database import get_db
        from backend.core.dependencies import get_active_user
        from backend.models.user import UserItem

        app = FastAPI()
        app.include_router(game_item_bundles.router)
        app.include_router(apps.router)
        app.dependency_overrides[get_active_user] = lambda: UserItem(id=USER_ID, name="Deleter", is_owner=True)
        app.dependency_overrides[get_db] = lambda: db
        with TestClient(app) as c:
            yield c

    @pytest.mark.parametrize("kind", ["app", "game"])
    def test_delete_logs_the_acting_user(self, client, db, roots, caplog, kind):
        make = _app if kind == "app" else _game
        bundle = make(db, "tool", file_path=roots["apps" if kind == "app" else "games"] / "tool" / "x.bin")
        base = f"/api/v1/{kind}-item-bundle/{bundle.id}"
        token = client.post(f"{base}/confirm-delete", params={"delete_media": "false"}).json()["confirmation_token"]

        with caplog.at_level("INFO", logger="backend.audit"):
            resp = client.delete(base, params={"confirmation_token": token, "delete_media": "false"})

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"skipped_file_count": 0}
        assert any(f"user {USER_ID} deleted {kind}_item_bundle {bundle.id}" in r.getMessage() for r in caplog.records)
