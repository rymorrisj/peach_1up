"""Route-level tests for Media CRUD (backend/api/routes/media.py), the
generic entity-link routes (backend/api/routes/entity_links.py), and the
MediaLink canonical-ordering / no-self-link invariant enforced by
make_entity_link() in backend/models/media.py.
"""

import pytest


def _owner_user():
    from backend.models.user import UserItem

    return UserItem(id=1, name="Owner", is_owner=True)


def _no_permission_user():
    from backend.models.user import UserItem

    return UserItem(id=2, name="Guest", is_owner=False, can_manage_media=False)


def _media_only_user():
    """can_manage_media but NOT can_manage_game, used to prove link creation
    needs authorization on BOTH entities, not just the one named in the URL."""
    from backend.models.user import UserItem

    return UserItem(id=3, name="Archivist", is_owner=False, can_manage_media=True, can_manage_game=False)


@pytest.fixture
def mem_db_session():
    from sqlmodel import SQLModel, Session, create_engine
    from sqlalchemy.pool import StaticPool
    import backend.models  # noqa: F401, registers all table models with SQLModel.metadata

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def client(mem_db_session, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import entity_links, media
    from backend.core.database import get_db
    from backend.core.dependencies import get_active_user

    # item_to_read/media_item_bundle_to_read compute cover_art_url/file_url
    # via _compute_media_url (backend/models/media.py), which reads
    # LIBRARY_PATH straight off backend.service.utils.settings, not through
    # the core.settings.get_settings() facade, so the usual get_settings
    # monkeypatch used elsewhere in this suite does not cover it. Patched
    # here the same way test_asset_fetch.py's tmp_lib fixture does.
    import backend.service.utils.settings as settings_mod

    def _fake_get(key, default=None):
        if key == "LIBRARY_PATH":
            return str(tmp_path)
        return default

    monkeypatch.setattr(settings_mod, "get", _fake_get)

    # POST /media-items confines file_path to MEDIA_PATH. Every create in
    # this module posts a /library/media/... path, so root MEDIA_PATH there.
    # media_env below overrides this with its own tmp media root.
    from pathlib import Path
    import backend.core.settings as core_settings

    monkeypatch.setattr(
        core_settings,
        "get_settings",
        lambda: _FakeMediaSettings(str(Path("/library/media").resolve())),
    )

    app = FastAPI()
    app.include_router(media.router)
    app.include_router(entity_links.router)
    app.dependency_overrides[get_active_user] = _owner_user
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session


def _make_software_collection(db, **overrides):
    from backend.models.game import GameItemBundle

    kwargs = dict(
        title="Doom",
        file_path="/library/games/dos/doom",
        platform="dos",
        slug="doom",
    )
    kwargs.update(overrides)
    collection = GameItemBundle(**kwargs)
    db.add(collection)
    db.commit()
    db.refresh(collection)
    return collection


# ---------------------------------------------------------------------------
# MediaItem CRUD
# ---------------------------------------------------------------------------


class TestMediaItemCrud:
    def test_create_read_update_delete(self, client):
        c, db = client

        create_resp = c.post(
            "/api/v1/media-items",
            json={
                "title": "Doom OST",
                "media_kind": "audio",
                "file_path": "/library/media/doom-ost.mp3",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        item = create_resp.json()
        assert item["slug"] == "doom-ost"
        item_id = item["id"]

        get_resp = c.get(f"/api/v1/media-item/{item_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["title"] == "Doom OST"

        list_resp = c.get("/api/v1/media-items")
        assert list_resp.status_code == 200
        assert any(i["id"] == item_id for i in list_resp.json()["items"])

        patch_resp = c.patch(f"/api/v1/media-item/{item_id}", json={"title": "Doom OST (Remastered)"})
        assert patch_resp.status_code == 200
        assert patch_resp.json()["title"] == "Doom OST (Remastered)"

        path = f"/api/v1/media-item/{item_id}"
        del_resp = c.delete(f"{path}?confirmation_token={_token(c, path)}")
        assert del_resp.status_code == 204

        from backend.models.media import MediaItem

        assert db.get(MediaItem, item_id) is None

    def test_get_unknown_id_is_404(self, client):
        c, _ = client
        resp = c.get("/api/v1/media-item/999")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# MediaItemBundle CRUD
# ---------------------------------------------------------------------------


class TestMediaItemBundleCrud:
    def test_create_read_update_delete(self, client):
        c, db = client

        create_resp = c.post(
            "/api/v1/media-item-bundles",
            json={"title": "Doom OST Collection", "media_kind": "audio"},
        )
        assert create_resp.status_code == 201, create_resp.text
        collection = create_resp.json()
        collection_id = collection["id"]

        get_resp = c.get(f"/api/v1/media-item-bundle/{collection_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["title"] == "Doom OST Collection"

        patch_resp = c.patch(
            f"/api/v1/media-item-bundle/{collection_id}",
            json={"title": "Renamed Collection"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["title"] == "Renamed Collection"

        path = f"/api/v1/media-item-bundle/{collection_id}"
        del_resp = c.delete(f"{path}?confirmation_token={_token(c, path)}")
        assert del_resp.status_code == 204

        from backend.models.media import MediaItemBundle

        assert db.get(MediaItemBundle, collection_id) is None

    def test_get_unknown_id_is_404(self, client):
        c, _ = client
        resp = c.get("/api/v1/media-item-bundle/999")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Cross-table slug uniqueness, MediaItem and MediaItemBundle share one slug
# namespace (see _unique_media_slug in backend/api/routes/media.py).
# ---------------------------------------------------------------------------


class TestCrossTableSlugUniqueness:
    def test_collection_title_colliding_with_item_slug_gets_suffixed(self, client):
        c, _ = client
        item_resp = c.post(
            "/api/v1/media-items",
            json={"title": "Shared Name", "media_kind": "audio", "file_path": "/library/media/a.mp3"},
        )
        assert item_resp.status_code == 201
        assert item_resp.json()["slug"] == "shared-name"

        collection_resp = c.post(
            "/api/v1/media-item-bundles",
            json={"title": "Shared Name", "media_kind": "audio"},
        )
        assert collection_resp.status_code == 201
        assert collection_resp.json()["slug"] == "shared-name-2"

    def test_item_title_colliding_with_collection_slug_gets_suffixed(self, client):
        c, _ = client
        collection_resp = c.post(
            "/api/v1/media-item-bundles",
            json={"title": "Shared Name", "media_kind": "audio"},
        )
        assert collection_resp.status_code == 201
        assert collection_resp.json()["slug"] == "shared-name"

        item_resp = c.post(
            "/api/v1/media-items",
            json={"title": "Shared Name", "media_kind": "audio", "file_path": "/library/media/a.mp3"},
        )
        assert item_resp.status_code == 201
        assert item_resp.json()["slug"] == "shared-name-2"


# ---------------------------------------------------------------------------
# Permission split, GET routes: any authenticated user. POST/PATCH/DELETE:
# require can_manage_media, 403 without it.
# ---------------------------------------------------------------------------


class TestPermissionSplit:
    def test_get_routes_succeed_without_can_manage_media(self, client):
        c, db = client
        from backend.models.media import MediaItem, MediaItemBundle

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        collection = MediaItemBundle(title="Y", media_kind="audio", slug="y")
        db.add(item)
        db.add(collection)
        db.commit()
        db.refresh(item)
        db.refresh(collection)

        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user

        assert c.get("/api/v1/media-items").status_code == 200
        assert c.get(f"/api/v1/media-item/{item.id}").status_code == 200
        assert c.get(f"/api/v1/media-item-bundle/{collection.id}").status_code == 200

    @pytest.mark.parametrize(
        "method,path,json",
        [
            ("post", "/api/v1/media-items", {"title": "X", "media_kind": "audio", "file_path": "/x.mp3"}),
            ("post", "/api/v1/media-item-bundles", {"title": "X", "media_kind": "audio"}),
        ],
    )
    def test_create_routes_require_can_manage_media(self, client, method, path, json):
        c, _ = client
        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user

        resp = getattr(c, method)(path, json=json)
        assert resp.status_code == 403

    def test_update_and_delete_require_can_manage_media(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)

        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user

        assert c.patch(f"/api/v1/media-item/{item.id}", json={"title": "Y"}).status_code == 403
        assert c.delete(f"/api/v1/media-item/{item.id}").status_code == 403


# ---------------------------------------------------------------------------
# Link / unlink, generic entity-link routes (backend/api/routes/entity_links.py).
# Canonical ordering sorts entity_a/entity_b ascending by (type, id): since
# "game_item_bundle" < "media_item" and "game_item_bundle" < "media_item_bundle"
# lexicographically, the game side always lands as entity_a regardless of
# which side the request names first. Tests assert on that fixed ordering.
# ---------------------------------------------------------------------------


class TestLinkUnlink:
    def test_link_and_unlink_media_item(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)
        collection = _make_software_collection(db)

        link_resp = c.post(
            f"/api/v1/entity-links/media_item/{item.id}",
            json={
                "target_entity_type": "game_item_bundle",
                "target_entity_id": collection.id,
                "link_note": "Theme song",
            },
        )
        assert link_resp.status_code == 201, link_resp.text
        body = link_resp.json()
        assert body["entity_a_type"] == "game_item_bundle"
        assert body["entity_a_id"] == collection.id
        assert body["entity_b_type"] == "media_item"
        assert body["entity_b_id"] == item.id

        get_resp = c.get(f"/api/v1/media-item/{item.id}")
        assert get_resp.status_code == 200
        linked = get_resp.json()["linked_items"]
        assert len(linked) == 1
        assert linked[0]["entity_type"] == "game_item_bundle"
        assert linked[0]["entity_id"] == collection.id

        unlink_resp = c.delete(
            f"/api/v1/entity-links/media_item/{item.id}",
            params={"target_entity_type": "game_item_bundle", "target_entity_id": collection.id},
        )
        assert unlink_resp.status_code == 204

        get_resp2 = c.get(f"/api/v1/media-item/{item.id}")
        assert get_resp2.json()["linked_items"] == []

    def test_link_and_unlink_media_collection(self, client):
        c, db = client
        from backend.models.media import MediaItemBundle

        media_collection = MediaItemBundle(title="Y", media_kind="audio", slug="y")
        db.add(media_collection)
        db.commit()
        db.refresh(media_collection)
        sw_collection = _make_software_collection(db)

        link_resp = c.post(
            f"/api/v1/entity-links/media_item_bundle/{media_collection.id}",
            json={"target_entity_type": "game_item_bundle", "target_entity_id": sw_collection.id},
        )
        assert link_resp.status_code == 201, link_resp.text
        body = link_resp.json()
        assert body["entity_a_type"] == "game_item_bundle"
        assert body["entity_a_id"] == sw_collection.id
        assert body["entity_b_type"] == "media_item_bundle"
        assert body["entity_b_id"] == media_collection.id

        unlink_resp = c.delete(
            f"/api/v1/entity-links/media_item_bundle/{media_collection.id}",
            params={"target_entity_type": "game_item_bundle", "target_entity_id": sw_collection.id},
        )
        assert unlink_resp.status_code == 204

    def test_link_unknown_item_is_404(self, client):
        c, db = client
        collection = _make_software_collection(db)
        resp = c.post(
            "/api/v1/entity-links/media_item/999",
            json={"target_entity_type": "game_item_bundle", "target_entity_id": collection.id},
        )
        assert resp.status_code == 404

    def test_link_unknown_game_collection_is_404(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)

        resp = c.post(
            f"/api/v1/entity-links/media_item/{item.id}",
            json={"target_entity_type": "game_item_bundle", "target_entity_id": 999},
        )
        assert resp.status_code == 404

    def test_link_unknown_entity_type_is_422(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)

        resp = c.post(
            f"/api/v1/entity-links/media_item/{item.id}",
            json={"target_entity_type": "not_a_real_type", "target_entity_id": 1},
        )
        assert resp.status_code == 422

    def test_self_link_is_422(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)

        resp = c.post(
            f"/api/v1/entity-links/media_item/{item.id}",
            json={"target_entity_type": "media_item", "target_entity_id": item.id},
        )
        assert resp.status_code == 422

    def test_unlink_missing_link_is_404(self, client):
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)
        collection = _make_software_collection(db)

        resp = c.delete(
            f"/api/v1/entity-links/media_item/{item.id}",
            params={"target_entity_type": "game_item_bundle", "target_entity_id": collection.id},
        )
        assert resp.status_code == 404

    def test_create_requires_authorization_on_both_entities(self, client):
        """A caller with can_manage_media but not can_manage_game must be
        rejected: creating a link touches two entities in two domains, and
        the two-sided check (backend/api/routes/entity_links.py's
        _resolve_link_entities) must not accept authorization on only one
        side, unlike tags.py's single-sided precedent."""
        c, db = client
        from backend.models.media import MediaItem

        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)
        collection = _make_software_collection(db)

        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _media_only_user

        resp = c.post(
            f"/api/v1/entity-links/media_item/{item.id}",
            json={"target_entity_type": "game_item_bundle", "target_entity_id": collection.id},
        )
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# MediaLink canonical-ordering / no-self-link invariant, enforced by
# make_entity_link() (backend/models/media.py) rather than a model
# validator. Unlike the old exactly-one-of-two-nullable-FKs shape, every
# MediaLink column is now always required, so there is no construction-time
# ambiguity left for a model_post_init to guard.
# ---------------------------------------------------------------------------


class TestMakeEntityLink:
    def test_self_link_is_rejected(self):
        from backend.models.media import make_entity_link

        with pytest.raises(ValueError):
            make_entity_link("media_item", 5, "media_item", 5)

    def test_canonical_ordering_is_independent_of_argument_order(self):
        from backend.models.media import make_entity_link

        forward = make_entity_link("media_item", 5, "game_item_bundle", 2)
        backward = make_entity_link("game_item_bundle", 2, "media_item", 5)

        assert (forward.entity_a_type, forward.entity_a_id, forward.entity_b_type, forward.entity_b_id) == (
            backward.entity_a_type,
            backward.entity_a_id,
            backward.entity_b_type,
            backward.entity_b_id,
        )
        assert forward.entity_a_type == "game_item_bundle"
        assert forward.entity_a_id == 2
        assert forward.entity_b_type == "media_item"
        assert forward.entity_b_id == 5

    def test_self_referential_media_to_media_link_is_accepted(self, mem_db_session):
        from backend.models.media import MediaItem, make_entity_link

        db = mem_db_session
        a = MediaItem(title="A", media_kind="text", file_path="/a.pdf", slug="a")
        b = MediaItem(title="B", media_kind="text", file_path="/b.pdf", slug="b")
        db.add(a)
        db.add(b)
        db.commit()
        db.refresh(a)
        db.refresh(b)

        link = make_entity_link("media_item", a.id, "media_item", b.id)
        db.add(link)
        db.flush()
        assert link.id is not None

    def test_duplicate_pair_violates_unique_constraint(self, mem_db_session):
        from sqlalchemy.exc import IntegrityError
        from backend.models.media import MediaItem, make_entity_link

        db = mem_db_session
        item = MediaItem(title="X", media_kind="audio", file_path="/x.mp3", slug="x")
        db.add(item)
        db.commit()
        db.refresh(item)
        collection = _make_software_collection(db)

        db.add(make_entity_link("media_item", item.id, "game_item_bundle", collection.id))
        db.flush()

        db.add(make_entity_link("game_item_bundle", collection.id, "media_item", item.id))
        with pytest.raises(IntegrityError):
            db.flush()


# ---------------------------------------------------------------------------
# cover_art_path validation on create and PATCH (MED-3), and the per-kind
# file_path extension check on item create (MED-11)
# ---------------------------------------------------------------------------


class _FakeMediaSettings:
    def __init__(self, media_path: str):
        self._media_path = media_path

    def get_env_var(self, key):
        return self._media_path if key == "MEDIA_PATH" else ""

    def get(self, key, default=None):
        return default


@pytest.fixture
def media_env(client, tmp_path, monkeypatch):
    """client plus MEDIA_PATH = tmp_path/software/media (inside the patched
    LIBRARY_PATH), with one valid cover image and a few decoys."""
    import backend.core.settings as core_settings

    media_root = tmp_path / "software" / "media"
    (media_root / "doom").mkdir(parents=True)
    cover = media_root / "doom" / "cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")
    (media_root / "doom" / "notes.txt").write_text("not an image")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")

    monkeypatch.setattr(core_settings, "get_settings", lambda: _FakeMediaSettings(str(media_root)))
    c, db = client
    return c, db, media_root, cover, outside


def _hostile_cover_paths(media_root, outside) -> list[str]:
    return [
        "../outside.png",  # relative traversal
        str(outside),  # absolute, outside MEDIA_PATH
        str(media_root / ".." / ".." / "outside.png"),  # absolute with traversal
        "\\\\attacker\\share\\cover.png",  # UNC
        "\\\\?\\C:\\Windows\\cover.png",  # device path
        "C:cover.png",  # drive-relative
        str(media_root / "doom" / "cover.png\x00.txt"),  # null byte
        str(media_root / "doom" / "notes.txt"),  # inside, but not an image
        str(media_root / "doom" / "missing.png"),  # inside, but does not exist
    ]


class TestMediaCoverArtPathValidation:
    def _create_item(self, c, **overrides):
        import os

        from backend.core.settings import get_settings

        # Inside whatever MEDIA_PATH the test patched in, so only cover_art_path is under test.
        file_path = os.path.join(get_settings().get_env_var("MEDIA_PATH"), "doom-ost.mp3")
        body = {"title": "Doom OST", "media_kind": "audio", "file_path": file_path}
        body.update(overrides)
        return c.post("/api/v1/media-items", json=body)

    def test_item_create_with_valid_cover_stores_canonical_path(self, media_env):
        c, db, media_root, cover, _ = media_env

        resp = self._create_item(c, cover_art_path=str(media_root / "doom" / ".." / "doom" / "cover.png"))

        assert resp.status_code == 201, resp.text
        assert resp.json()["cover_art_path"] == str(cover.resolve())
        from backend.models.media import MediaItemBundle

        bundle = db.get(MediaItemBundle, resp.json()["media_item_bundle_id"])
        assert bundle.cover_art_path == str(cover.resolve())  # implicit bundle gets the same canonical path

    def test_item_create_rejects_hostile_cover_paths(self, media_env):
        c, db, media_root, _, outside = media_env
        from backend.models.media import MediaItem, MediaItemBundle

        for raw in _hostile_cover_paths(media_root, outside):
            resp = self._create_item(c, cover_art_path=raw)
            assert resp.status_code == 422, (raw, resp.text)
        assert db.query(MediaItem).count() == 0
        assert db.query(MediaItemBundle).count() == 0

    def test_every_rejected_cover_gets_the_same_422_that_never_echoes_the_path(self, media_env):
        c, _, media_root, _, outside = media_env
        paths = [*_hostile_cover_paths(media_root, outside), str(outside.parent / "nope.png")]

        responses = [self._create_item(c, cover_art_path=raw) for raw in paths]

        assert {(r.status_code, r.text) for r in responses} == {
            (422, '{"detail":"This file cannot be used as cover art."}')
        }

    def test_a_hidden_items_image_answers_like_a_missing_one(self, media_env):
        from backend.core.dependencies import get_active_user
        from backend.models.media import MediaItem, MediaItemBundle
        from backend.models.media_restriction import MediaRestriction

        c, db, media_root, cover, _ = media_env
        hidden = _media_bundle(db, "Hidden", [cover.resolve()])
        seen = _media_bundle(db, "Seen", [media_root / "doom" / "seen.png"])
        db.add(MediaRestriction(user_item_id=3, media_item_bundle_id=hidden.id))
        db.commit()
        c.app.dependency_overrides[get_active_user] = _media_only_user
        missing = media_root / "doom" / "missing.png"

        attempts = [
            c.patch(f"/api/v1/media-item-bundle/{seen.id}", json={"cover_art_path": str(raw)})
            for raw in (cover, missing)
        ]
        attempts += [self._create_item(c, cover_art_path=str(raw)) for raw in (cover, missing)]

        assert {(r.status_code, r.text) for r in attempts} == {
            (422, '{"detail":"This file cannot be used as cover art."}')
        }
        # Nor may a new item claim the hidden file, which would expose it on /media.
        claim = c.post("/api/v1/media-items", json={"title": "Claim", "media_kind": "image", "file_path": str(cover)})
        assert claim.status_code == 422, claim.text
        assert str(cover) not in claim.text
        assert db.query(MediaItem).count() == 2
        assert db.query(MediaItemBundle).count() == 2
        db.refresh(seen)
        assert seen.cover_art_path is None

    def test_a_manager_may_use_a_file_of_a_visible_item(self, media_env):
        from backend.core.dependencies import get_active_user

        c, db, _, cover, _ = media_env
        seen = _media_bundle(db, "Seen", [cover.resolve()])
        c.app.dependency_overrides[get_active_user] = _media_only_user

        resp = c.patch(f"/api/v1/media-item-bundle/{seen.id}", json={"cover_art_path": str(cover)})

        assert resp.status_code == 200, resp.text

    def test_item_patch_rejects_hostile_cover_paths_and_leaves_row_unchanged(self, media_env):
        c, db, media_root, cover, outside = media_env
        item_id = self._create_item(c, cover_art_path=str(cover)).json()["id"]

        for raw in _hostile_cover_paths(media_root, outside):
            resp = c.patch(f"/api/v1/media-item/{item_id}", json={"cover_art_path": raw})
            assert resp.status_code == 422, (raw, resp.text)

        assert c.get(f"/api/v1/media-item/{item_id}").json()["cover_art_path"] == str(cover.resolve())

    def test_item_patch_valid_cover_and_clear(self, media_env):
        c, _, _, cover, _ = media_env
        item_id = self._create_item(c).json()["id"]

        resp = c.patch(f"/api/v1/media-item/{item_id}", json={"cover_art_path": str(cover)})
        assert resp.status_code == 200, resp.text
        assert resp.json()["cover_art_path"] == str(cover.resolve())

        for clear in (None, "", "   "):
            resp = c.patch(f"/api/v1/media-item/{item_id}", json={"cover_art_path": clear})
            assert resp.status_code == 200, resp.text
            assert resp.json()["cover_art_path"] is None

    def test_item_patch_without_cover_field_skips_validation(self, media_env, monkeypatch):
        """A title-only PATCH never consults MEDIA_PATH."""
        import backend.core.settings as core_settings

        c, *_ = media_env
        item_id = self._create_item(c).json()["id"]

        def _raise():
            raise RuntimeError("must not be called")

        monkeypatch.setattr(core_settings, "get_settings", _raise)
        resp = c.patch(f"/api/v1/media-item/{item_id}", json={"title": "Renamed"})
        assert resp.status_code == 200, resp.text

    def test_bundle_create_valid_and_hostile(self, media_env):
        c, db, media_root, cover, outside = media_env
        from backend.models.media import MediaItemBundle

        ok = c.post(
            "/api/v1/media-item-bundles",
            json={"title": "Doom Art", "media_kind": "image", "cover_art_path": str(cover)},
        )
        assert ok.status_code == 201, ok.text
        assert ok.json()["cover_art_path"] == str(cover.resolve())

        for raw in _hostile_cover_paths(media_root, outside):
            resp = c.post(
                "/api/v1/media-item-bundles",
                json={"title": "Bad Art", "media_kind": "image", "cover_art_path": raw},
            )
            assert resp.status_code == 422, (raw, resp.text)
        assert db.query(MediaItemBundle).count() == 1

    def test_bundle_patch_valid_hostile_and_clear(self, media_env):
        c, _, media_root, cover, outside = media_env
        bundle_id = c.post(
            "/api/v1/media-item-bundles",
            json={"title": "Doom Art", "media_kind": "image"},
        ).json()["id"]

        for raw in _hostile_cover_paths(media_root, outside):
            resp = c.patch(f"/api/v1/media-item-bundle/{bundle_id}", json={"cover_art_path": raw})
            assert resp.status_code == 422, (raw, resp.text)

        resp = c.patch(f"/api/v1/media-item-bundle/{bundle_id}", json={"cover_art_path": str(cover)})
        assert resp.status_code == 200, resp.text
        assert resp.json()["cover_art_path"] == str(cover.resolve())

        resp = c.patch(f"/api/v1/media-item-bundle/{bundle_id}", json={"cover_art_path": None})
        assert resp.status_code == 200
        assert resp.json()["cover_art_path"] is None

    def test_cover_rejected_when_media_path_unset(self, client, tmp_path, monkeypatch):
        import backend.core.settings as core_settings

        c, _ = client
        cover = tmp_path / "cover.png"
        cover.write_bytes(b"\x89PNG\r\n\x1a\n")
        monkeypatch.setattr(core_settings, "get_settings", lambda: _FakeMediaSettings(""))

        resp = self._create_item(c, cover_art_path=str(cover))

        assert resp.status_code == 503


class TestMediaItemFilePathValidation:
    """MediaItem.file_path on create: normalise_path plus MEDIA_PATH
    confinement, the same rule as cover_art_path. MediaItemUpdate has no
    file_path, so PATCH cannot set it."""

    def _create(self, c, file_path):
        return c.post("/api/v1/media-items", json={"title": "Track", "media_kind": "audio", "file_path": file_path})

    def test_inside_media_root_stores_canonical_path(self, media_env):
        c, db, media_root, _, _ = media_env

        resp = self._create(c, str(media_root / "doom" / ".." / "doom" / "track.mp3"))

        assert resp.status_code == 201, resp.text
        assert resp.json()["file_path"] == str((media_root / "doom" / "track.mp3").resolve())

    def test_hostile_paths_are_one_422_and_create_nothing(self, media_env):
        c, db, media_root, _, _ = media_env
        from backend.models.media import MediaItem, MediaItemBundle

        hostile = [
            "../outside.mp3",  # relative traversal
            str(media_root.parent / "outside.mp3"),  # absolute, outside MEDIA_PATH
            str(media_root / ".." / ".." / "outside.mp3"),  # absolute with traversal
            "\\\\attacker\\share\\track.mp3",  # UNC
            "\\\\?\\C:\\Windows\\track.mp3",  # device path
            "C:track.mp3",  # drive-relative
            str(media_root / "doom" / "a\x00b.mp3"),  # null byte
        ]
        for raw in hostile:
            resp = self._create(c, raw)
            assert resp.status_code == 422, (raw, resp.text)
            assert resp.json()["detail"] == "file_path must be inside the media library (MEDIA_PATH)."
        assert db.query(MediaItem).count() == 0
        assert db.query(MediaItemBundle).count() == 0

    def test_media_path_unset_is_503(self, client, monkeypatch):
        import backend.core.settings as core_settings

        c, db = client
        monkeypatch.setattr(core_settings, "get_settings", lambda: _FakeMediaSettings(""))

        assert self._create(c, "/library/media/track.mp3").status_code == 503

    def test_patch_cannot_change_file_path(self, media_env):
        c, db, media_root, _, _ = media_env
        created = self._create(c, str(media_root / "doom" / "track.mp3")).json()

        resp = c.patch(f"/api/v1/media-item/{created['id']}", json={"file_path": "\\\\attacker\\share\\x.mp3"})

        assert resp.status_code == 200, resp.text
        assert resp.json()["file_path"] == created["file_path"]


class TestMediaItemFileKindExtension:
    @pytest.mark.parametrize(
        "kind,file_path",
        [
            ("audio", "/library/media/x.png"),
            ("image", "/library/media/x.mp3"),
            ("text", "/library/media/x.html"),
            ("image", "/library/media/x.svg"),
            ("video", "/library/media/x"),
        ],
    )
    def test_mismatched_or_disallowed_extension_is_422(self, client, kind, file_path):
        c, db = client
        from backend.models.media import MediaItem

        resp = c.post("/api/v1/media-items", json={"title": "X", "media_kind": kind, "file_path": file_path})

        assert resp.status_code == 422, resp.text
        assert db.query(MediaItem).count() == 0

    @pytest.mark.parametrize(
        "kind,file_path",
        [
            ("audio", "/library/media/x.FLAC"),
            ("image", "/library/media/x.webp"),
            ("text", "/library/media/x.pdf"),
            ("video", "/library/media/x.mkv"),
            ("audio", "/library/media/soundtrack.zip"),
        ],
    )
    def test_matching_extension_is_accepted(self, client, kind, file_path):
        c, _ = client

        resp = c.post(
            "/api/v1/media-items", json={"title": f"X {kind} {file_path}", "media_kind": kind, "file_path": file_path}
        )

        assert resp.status_code == 201, resp.text


# MED-17: delete clears cover references and removes only app-owned,
# unreferenced files, mirroring game delete's delete_media handling


def _file(path, body=b"\xff\xd8\xffdata"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def _media_bundle(db, title, files, cover=None):
    from backend.models.media import MediaItem, MediaItemBundle

    bundle = MediaItemBundle(
        title=title,
        media_kind="image",
        slug=title.lower().replace(" ", "-"),
        cover_art_path=str(cover) if cover else None,
    )
    db.add(bundle)
    db.flush()
    for i, f in enumerate(files):
        db.add(MediaItem(title=f"{title} {i}", media_kind="image", file_path=str(f), media_item_bundle_id=bundle.id))
    db.commit()
    db.refresh(bundle)
    return bundle


def _game_with_disc(db, slug, cover_path):
    from backend.models.game import GameItem

    game = _make_software_collection(db, slug=slug, title=slug)
    disc = GameItem(
        game_item_bundle_id=game.id,
        file_path=f"/library/games/{slug}.img",
        cover_art_path=str(cover_path) if cover_path else None,
    )
    db.add(disc)
    db.commit()
    db.refresh(disc)
    return game, disc


def _token(c, path, delete_media=None):
    """The token is bound to the delete_media value, so it must match the DELETE's."""
    params = {} if delete_media is None else {"delete_media": str(delete_media).lower()}
    resp = c.post(f"{path}/confirm-delete", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()["confirmation_token"]


class TestMediaDeleteFiles:
    def test_bundle_delete_removes_owned_files_and_clears_covers(self, media_env):
        from backend.models.media import MediaItemBundle

        c, db, media_root, _, _ = media_env
        shot = _file(media_root / "doom-shots" / "screenshot-0.jpg")
        bundle = _media_bundle(db, "Doom Shots", [shot], cover=shot)
        other = _media_bundle(db, "Other", [], cover=shot)
        _, disc = _game_with_disc(db, "doom-game", shot)

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        resp = c.delete(f"{path}?confirmation_token={_token(c, path, True)}&delete_media=true")

        assert resp.status_code == 204, resp.text
        assert not shot.exists()
        assert not shot.parent.exists()
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id) is None
        assert db.get(MediaItemBundle, other.id).cover_art_path is None
        assert db.get(type(disc), disc.id).cover_art_path is None

    def test_file_used_by_another_row_is_kept_and_its_covers_stay(self, media_env):
        c, db, media_root, _, _ = media_env
        shared = _file(media_root / "shared" / "box.jpg")
        bundle = _media_bundle(db, "First", [shared])
        _media_bundle(db, "Second", [shared])
        _, disc = _game_with_disc(db, "kept-game", shared)

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path, True)}&delete_media=true").status_code == 204

        assert shared.exists()
        db.expire_all()
        assert db.get(type(disc), disc.id).cover_art_path == str(shared)

    def test_files_outside_media_path_are_never_removed(self, media_env, tmp_path):
        c, db, _, _, outside = media_env
        bundle = _media_bundle(db, "Outside", [outside])

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path, True)}&delete_media=true").status_code == 204

        assert outside.exists()

    def test_app_internal_game_covers_are_never_removed(self, media_env):
        c, db, media_root, _, _ = media_env
        disc_cover = _file(media_root / "_game_covers" / "game-item-7.jpg")
        bundle = _media_bundle(db, "Pointing at a disc cover", [disc_cover])

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path, True)}&delete_media=true").status_code == 204

        assert disc_cover.exists()

    def test_without_delete_media_files_and_covers_stay(self, media_env):
        c, db, media_root, _, _ = media_env
        shot = _file(media_root / "keep" / "shot.jpg")
        bundle = _media_bundle(db, "Keep Files", [shot])
        _, disc = _game_with_disc(db, "keep-game", shot)

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path)}").status_code == 204

        assert shot.exists()
        db.expire_all()
        assert db.get(type(disc), disc.id).cover_art_path == str(shot)

    def test_delete_media_without_a_token_is_400_and_nothing_changes(self, media_env):
        from backend.models.media import MediaItemBundle

        c, db, media_root, _, _ = media_env
        shot = _file(media_root / "guarded" / "shot.jpg")
        bundle = _media_bundle(db, "Guarded", [shot])

        resp = c.delete(f"/api/v1/media-item-bundle/{bundle.id}?delete_media=true")

        assert resp.status_code == 400
        assert shot.exists()
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id) is not None

    @pytest.mark.parametrize("route", ["media-item-bundle", "media-item"])
    def test_any_delete_without_a_token_is_400(self, media_env, route):
        from backend.models.media import MediaItem, MediaItemBundle

        c, db, media_root, _, _ = media_env
        bundle = _media_bundle(db, f"Tokenless {route}", [_file(media_root / route / "x.jpg")])
        target = bundle.id if route == "media-item-bundle" else bundle.items[0].id

        resp = c.delete(f"/api/v1/{route}/{target}?delete_media=false")

        assert resp.status_code == 400
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id) is not None
        assert db.query(MediaItem).count() == 1

    def test_invalid_token_is_400(self, media_env):
        c, db, media_root, _, _ = media_env
        bundle = _media_bundle(db, "Bad Token", [_file(media_root / "bad" / "x.jpg")])

        resp = c.delete(f"/api/v1/media-item-bundle/{bundle.id}?confirmation_token=nope")

        assert resp.status_code == 400

    def test_token_for_another_bundle_is_rejected(self, media_env):
        c, db, media_root, _, _ = media_env
        first = _media_bundle(db, "One", [_file(media_root / "one" / "x.jpg")])
        second = _media_bundle(db, "Two", [_file(media_root / "two" / "x.jpg")])

        token = _token(c, f"/api/v1/media-item-bundle/{first.id}")
        resp = c.delete(f"/api/v1/media-item-bundle/{second.id}?confirmation_token={token}&delete_media=true")

        assert resp.status_code == 400
        assert (media_root / "two" / "x.jpg").exists()

    def test_token_is_bound_to_the_delete_media_choice(self, media_env):
        from backend.models.media import MediaItemBundle

        c, db, media_root, _, _ = media_env
        shot = _file(media_root / "bound" / "shot.jpg")
        bundle = _media_bundle(db, "Bound", [shot])
        path = f"/api/v1/media-item-bundle/{bundle.id}"

        token = _token(c, path, False)
        resp = c.delete(f"{path}?confirmation_token={token}&delete_media=true")

        assert resp.status_code == 400
        assert "Preview and confirm" in resp.json()["detail"]
        assert shot.exists()
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id) is not None

    def test_token_is_bound_to_the_items_it_was_issued_for(self, media_env):
        from backend.models.media import MediaItem, MediaItemBundle

        c, db, media_root, _, _ = media_env
        first = _file(media_root / "set" / "a.jpg")
        late = _file(media_root / "set" / "late.jpg")
        bundle = _media_bundle(db, "Set", [first])
        path = f"/api/v1/media-item-bundle/{bundle.id}"

        token = _token(c, path, True)
        db.add(MediaItem(title="Late", media_kind="image", file_path=str(late), media_item_bundle_id=bundle.id))
        db.commit()
        resp = c.delete(f"{path}?confirmation_token={token}&delete_media=true")

        assert resp.status_code == 400
        assert first.exists()
        assert late.exists()
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id) is not None

    def test_global_setting_applies_when_delete_media_is_omitted(self, media_env, monkeypatch):
        import backend.core.settings as core_settings

        c, db, media_root, _, _ = media_env

        class _DeleteOn(_FakeMediaSettings):
            def get(self, key, default=None):
                return True if key == "delete_media_on_removal" else default

        monkeypatch.setattr(core_settings, "get_settings", lambda: _DeleteOn(str(media_root)))
        shot = _file(media_root / "global" / "shot.jpg")
        bundle = _media_bundle(db, "Global", [shot])

        assert c.delete(f"/api/v1/media-item-bundle/{bundle.id}").status_code == 400
        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path)}").status_code == 204
        assert not shot.exists()

    def test_item_delete_removes_its_file_and_clears_its_bundle_cover(self, media_env):
        from backend.models.media import MediaItemBundle

        c, db, media_root, _, _ = media_env
        first = _file(media_root / "pair" / "a.jpg")
        second = _file(media_root / "pair" / "b.jpg")
        bundle = _media_bundle(db, "Pair", [first, second], cover=first)
        item_id = next(i.id for i in bundle.items if i.file_path == str(first))

        path = f"/api/v1/media-item/{item_id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path, True)}&delete_media=true").status_code == 204

        assert not first.exists()
        assert second.exists()
        db.expire_all()
        assert db.get(MediaItemBundle, bundle.id).cover_art_path is None

    def test_bundle_delete_drops_item_links_too(self, media_env):
        from backend.models.media import MediaLink, make_entity_link

        c, db, media_root, _, _ = media_env
        bundle = _media_bundle(db, "Linked", [_file(media_root / "linked" / "x.jpg")])
        game = _make_software_collection(db, slug="linked-game", title="Linked Game")
        db.add(make_entity_link("media_item", bundle.items[0].id, "game_item_bundle", game.id))
        db.commit()

        path = f"/api/v1/media-item-bundle/{bundle.id}"
        assert c.delete(f"{path}?confirmation_token={_token(c, path)}").status_code == 204

        assert db.query(MediaLink).count() == 0

    def test_delete_preview_reports_files_and_covers(self, media_env):
        c, db, media_root, _, _ = media_env
        owned = _file(media_root / "preview" / "a.jpg")
        shared = _file(media_root / "preview" / "b.jpg")
        bundle = _media_bundle(db, "Preview", [owned, shared])
        _media_bundle(db, "Holder", [shared], cover=owned)
        _game_with_disc(db, "preview-game", owned)

        resp = c.get(f"/api/v1/media-item-bundle/{bundle.id}/delete-preview")

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "file_count": 2,
            "removable_file_count": 1,
            "game_cover_count": 1,
            "app_cover_count": 0,
            "media_cover_count": 1,
        }


# MED-18: apply-cover-art-to-linked-games is one transaction


class TestApplyCoverArtToGamesTransaction:
    def _setup(self, db, media_root):
        from backend.models.media import make_entity_link

        art = _file(media_root / "art" / "box.jpg")
        bundle = _media_bundle(db, "Art", [art])
        discs = []
        for slug in ("game-a", "game-b"):
            game, disc = _game_with_disc(db, slug, None)
            db.add(make_entity_link("media_item_bundle", bundle.id, "game_item_bundle", game.id))
            discs.append(disc)
        db.commit()
        return art, bundle, discs

    def test_all_linked_games_are_updated(self, media_env):
        c, db, media_root, _, _ = media_env
        art, bundle, discs = self._setup(db, media_root)

        resp = c.post(
            f"/api/v1/media-item-bundle/{bundle.id}/apply-cover-art-to-linked-games",
            json={"file_path": str(art)},
        )

        assert resp.status_code == 200, resp.text
        assert len(resp.json()) == 2
        db.expire_all()
        assert all(db.get(type(d), d.id).cover_art_path == str(art.resolve()) for d in discs)

    def test_a_missing_file_and_a_foreign_path_get_the_same_422(self, media_env):
        from backend.models.media import make_entity_link

        c, db, media_root, _, _ = media_env
        gone = media_root / "art" / "gone.jpg"
        bundle = _media_bundle(db, "Gone", [gone])
        game, _disc = _game_with_disc(db, "game-c", None)
        db.add(make_entity_link("media_item_bundle", bundle.id, "game_item_bundle", game.id))
        db.commit()

        for path in (gone, media_root / "doom" / "cover.png", media_root / "doom" / "nope.png"):
            resp = c.post(
                f"/api/v1/media-item-bundle/{bundle.id}/apply-cover-art-to-linked-games",
                json={"file_path": str(path)},
            )

            assert resp.status_code == 422, resp.text
            assert resp.json()["detail"] == "This file cannot be used as cover art."

    def test_failure_on_the_second_game_leaves_the_first_unchanged(self, media_env, monkeypatch):
        from backend.models.game import GameItemBundle

        c, db, media_root, _, _ = media_env
        art, bundle, discs = self._setup(db, media_root)
        real_get = db.get
        seen: list[int] = []

        def _get(model, ident, *args, **kwargs):
            if model is GameItemBundle:
                seen.append(ident)
                if len(seen) == 2:
                    raise RuntimeError("database is locked")
            return real_get(model, ident, *args, **kwargs)

        monkeypatch.setattr(db, "get", _get)
        with pytest.raises(RuntimeError):
            c.post(
                f"/api/v1/media-item-bundle/{bundle.id}/apply-cover-art-to-linked-games",
                json={"file_path": str(art)},
            )
        monkeypatch.setattr(db, "get", real_get)

        db.expire_all()
        assert all(db.get(type(d), d.id).cover_art_path is None for d in discs)
