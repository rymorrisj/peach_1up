"""Route-level tests for GET /media/{file_path} and the SPA fallback in
backend/main.py.

backend.main calls init_settings() at import, which would open the real
settings DB. The fixture pre-seeds settings state and marks it initialised so
that call is a no-op, and get_db is overridden with an in-memory session. The
lifespan never runs because TestClient is not used as a context manager.
"""

import importlib.util
import sys
from urllib.parse import quote

import pytest


def _with_client_ip(app, host: str):
    async def _wrapper(scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (host, 50000)}
        await app(scope, receive, send)

    return _wrapper


@pytest.fixture
def media_client(tmp_path, monkeypatch):
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine
    from fastapi.testclient import TestClient

    import backend.api.middleware.security as security_module
    import backend.core.settings as core_settings
    import backend.service.utils.settings as settings_state
    import backend.models  # noqa: F401, registers all table models with SQLModel.metadata

    library_root = tmp_path / "library"
    library_root.mkdir()
    (library_root / "cover.png").write_bytes(b"png-bytes")
    (tmp_path / "outside.txt").write_text("secret")

    media_root = library_root / "software" / "media"
    (media_root / "doom").mkdir(parents=True)
    for name, data in {
        "track.mp3": b"ID3audio",
        "notes.txt": b"plain text",
        "manual.pdf": b"%PDF-1.4",
        "pack.zip": b"PK\x03\x04",
        "page.html": b"<script>alert(1)</script>",
        "art.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        "page.xhtml": b"<html/>",
        "app.js": b"alert(1)",
        "photo.JPG": b"\xff\xd8\xff",
    }.items():
        (media_root / "doom" / name).write_bytes(data)
    games_root = library_root / "software" / "games" / "nes" / "mario"
    games_root.mkdir(parents=True)
    (games_root / "mario.zip").write_bytes(b"PK\x03\x04rom")
    (games_root / "mario.nes").write_bytes(b"NES\x1a")

    monkeypatch.setattr(core_settings, "_initialised", True)
    # Simulate a configured install: while first-run is incomplete,
    # FirstRunGuardMiddleware redirects extensionless non-API paths to
    # /first-run, which the SPA fallback answers with index.html (200).
    monkeypatch.setattr(security_module, "_first_run_done_cache", True)
    monkeypatch.setattr(
        settings_state,
        "_state",
        {
            "LIBRARY_PATH": str(library_root),
            "ALLOW_NETWORK_ACCESS": False,
            "_env": {"MEDIA_PATH": str(media_root)},
        },
    )

    from backend.core.database import get_db
    from backend.main import app

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_db] = lambda: session
        try:
            yield TestClient(_with_client_ip(app, "127.0.0.1"), base_url="http://localhost"), session
        finally:
            app.dependency_overrides.pop(get_db, None)


def _logged_in_cookie(db, *, is_owner=True, **fields) -> str:
    from backend.core.identity import issue_session
    from backend.models.user import UserItem

    user = UserItem(name="Viewer", is_owner=is_owner, is_admin=False, **fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    token, _ = issue_session(db, user)
    return f"peach_token={user.id}.{token}"


class TestMediaRouteAuth:
    def test_preflight_with_a_disallowed_host_is_refused(self, media_client):
        """On the real app the Host check must run before CORS answers a preflight."""
        client, _ = media_client
        headers = {"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"}

        allowed = client.options("/media/cover.png", headers=headers)
        refused = client.options("/media/cover.png", headers={**headers, "Host": "evil.example"})

        assert allowed.status_code == 200, allowed.text
        assert refused.status_code == 400, refused.text

    def test_no_session_is_401(self, media_client):
        client, _ = media_client

        resp = client.get("/media/cover.png")

        assert resp.status_code == 401, resp.text

    def test_malformed_cookie_is_401(self, media_client):
        client, _ = media_client

        resp = client.get("/media/cover.png", headers={"Cookie": "peach_token=not-a-session"})

        assert resp.status_code == 401, resp.text

    def test_stale_token_is_401(self, media_client):
        client, db = media_client
        cookie = _logged_in_cookie(db)
        user_id = cookie.split("=", 1)[1].split(".", 1)[0]

        resp = client.get("/media/cover.png", headers={"Cookie": f"peach_token={user_id}.wrong"})

        assert resp.status_code == 401, resp.text

    def test_valid_session_serves_file(self, media_client):
        client, db = media_client

        resp = client.get("/media/cover.png", headers={"Cookie": _logged_in_cookie(db)})

        assert resp.status_code == 200, resp.text
        assert resp.content == b"png-bytes"

    def test_valid_session_missing_file_is_404(self, media_client):
        client, db = media_client

        resp = client.get("/media/absent.png", headers={"Cookie": _logged_in_cookie(db)})

        assert resp.status_code == 404

    def test_valid_session_traversal_is_404(self, media_client):
        client, db = media_client

        resp = client.get("/media/..%2Foutside.txt", headers={"Cookie": _logged_in_cookie(db)})

        assert resp.status_code == 404


class TestMediaRouteHardening:
    """MED-10 / MED-11: lexical URL-path validation before any disk access,
    an extension allowlist, nosniff on every response, and attachment
    disposition for everything that is not a plain raster image."""

    def _get(self, media_client, path: str):
        client, db = media_client
        return client.get(f"/media/{path}", headers={"Cookie": _logged_in_cookie(db)})

    def test_inline_image_has_nosniff_and_no_attachment(self, media_client):
        resp = self._get(media_client, "cover.png")

        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-type"] == "image/png"
        assert "attachment" not in resp.headers.get("content-disposition", "")

    def test_uppercase_image_extension_is_inline(self, media_client):
        resp = self._get(media_client, "software/media/doom/photo.JPG")

        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert "attachment" not in resp.headers.get("content-disposition", "")

    @pytest.mark.parametrize("name", ["track.mp3", "notes.txt", "manual.pdf", "pack.zip"])
    def test_non_image_is_served_as_attachment_with_nosniff(self, media_client, name):
        resp = self._get(media_client, f"software/media/doom/{name}")

        assert resp.status_code == 200, resp.text
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-disposition"].startswith("attachment")

    @pytest.mark.parametrize("name", ["page.html", "art.svg", "page.xhtml", "app.js"])
    def test_active_content_extension_is_404(self, media_client, name):
        resp = self._get(media_client, f"software/media/doom/{name}")

        assert resp.status_code == 404

    def test_rom_extension_outside_allowlist_is_404(self, media_client):
        resp = self._get(media_client, "software/games/nes/mario/mario.nes")

        assert resp.status_code == 404

    def test_archive_outside_media_path_is_404(self, media_client):
        """A .zip elsewhere in the library is typically a ROM or BIOS pack."""
        resp = self._get(media_client, "software/games/nes/mario/mario.zip")

        assert resp.status_code == 404

    def test_directory_is_404(self, media_client):
        resp = self._get(media_client, "software/media/doom")

        assert resp.status_code == 404
        assert "text/html" not in resp.headers.get("content-type", "")

    @pytest.mark.parametrize(
        "path",
        [
            "..%2Foutside.txt",
            "software/..%2F..%2Foutside.txt",
            "%5C%5Cattacker%5Cshare%5Cx.png",  # \\attacker\share\x.png
            "%2F%2Fattacker%2Fshare%2Fx.png",  # //attacker/share/x.png
            "C:%5CWindows%5Cwin.png",  # drive-absolute
            "C:x.png",  # drive-relative
            "%2Fetc%2Fx.png",  # absolute
            "cover.png:stream",  # NTFS alternate data stream
            "~%2Fcover.png",  # home-relative
        ],
    )
    def test_hostile_paths_are_404_without_touching_disk(self, media_client, monkeypatch, path):
        """Rejected before Path.resolve() runs, so a UNC path never reaches
        the SMB client."""
        from pathlib import Path

        real_resolve = Path.resolve

        def _guard(self, *args, **kwargs):
            if str(self).replace("\\", "/").startswith("//"):
                raise AssertionError(f"resolve() reached for {self!s}")
            return real_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", _guard)
        resp = self._get(media_client, path)

        assert resp.status_code == 404


def _game_cover(db, slug, cover, rating):
    from backend.models.game import GameItem, GameItemBundle

    game = GameItemBundle(title=slug, platform="dos", slug=slug, content_rating=rating)
    db.add(game)
    db.flush()
    db.add(GameItem(game_item_bundle_id=game.id, file_path=f"/games/{slug}.img", cover_art_path=str(cover)))
    db.commit()
    return game


def _media(db, slug, *, game=None, file=None, item_cover=None, bundle_cover=None, rating=None):
    from backend.models.media import MediaItem, MediaItemBundle, make_entity_link

    bundle = MediaItemBundle(
        title=slug,
        media_kind="image",
        slug=slug,
        content_rating=rating,
        cover_art_path=str(bundle_cover) if bundle_cover else None,
    )
    db.add(bundle)
    db.flush()
    db.add(
        MediaItem(
            title=slug,
            media_kind="image",
            file_path=str(file or f"/media/{slug}.png"),
            cover_art_path=str(item_cover) if item_cover else None,
            media_item_bundle_id=bundle.id,
        )
    )
    if game is not None:
        db.add(make_entity_link("media_item_bundle", bundle.id, "game_item_bundle", game.id))
    db.commit()
    return bundle


def _app_cover(db, slug, cover):
    from backend.models.app import AppItem, AppItemBundle

    app = AppItemBundle(title=slug, platform="ps1", slug=slug)
    db.add(app)
    db.flush()
    db.add(AppItem(app_item_bundle_id=app.id, file_path=f"/apps/{slug}.exe", cover_art_path=str(cover)))
    db.commit()
    return app


class TestMediaRouteVisibility:
    """A non-owner is served only a file a row they may see owns. Hidden,
    unowned and missing files answer exactly alike."""

    @pytest.fixture
    def image(self, media_client, tmp_path):
        def _make(name):
            path = (tmp_path / "library" / "art" / name).resolve()
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"png")
            return path

        return _make

    def _get(self, media_client, *names, **user):
        client, db = media_client
        user = {"is_owner": False, "max_content_rating": "E", **user}
        headers = {"Cookie": _logged_in_cookie(db, **user)}
        return [client.get(f"/media/art/{name}", headers=headers) for name in names]

    def test_hidden_unowned_and_missing_are_the_same_404(self, media_client, image):
        _, db = media_client
        hidden = _game_cover(db, "hidden", image("hidden.png"), "M")
        files = {"file": image("shot.png"), "item_cover": image("item.png"), "bundle_cover": image("b.png")}
        _media(db, "shots", game=hidden, **files)
        image("unowned.png")

        names = ("hidden.png", "shot.png", "item.png", "b.png", "unowned.png", "missing.png")
        responses = self._get(media_client, *names)

        assert {r.status_code for r in responses} == {404}
        for r in responses:
            r.headers.pop("x-request-id", None)
        assert len({(r.content, tuple(sorted(r.headers.items()))) for r in responses}) == 1

    def test_blocklisted_app_cover_is_404_for_that_user_only(self, media_client, image):
        from backend.models.media_restriction import MediaRestriction
        from backend.models.user import UserItem

        client, db = media_client
        app = _app_cover(db, "tool", image("app.png"))
        cookie = _logged_in_cookie(db, is_owner=False)
        assert client.get("/media/art/app.png", headers={"Cookie": cookie}).status_code == 200

        user_id = db.query(UserItem.id).scalar()
        db.add(MediaRestriction(user_item_id=user_id, app_item_bundle_id=app.id))
        db.commit()

        assert client.get("/media/art/app.png", headers={"Cookie": cookie}).status_code == 404

    def test_success_is_private_no_cache_with_an_etag_and_errors_are_not(self, media_client, image):
        client, db = media_client
        _app_cover(db, "tool", image("app.png"))
        cookie = {"Cookie": _logged_in_cookie(db, is_owner=False)}

        first = client.get("/media/art/app.png", headers=cookie)
        again = client.get("/media/art/app.png", headers={**cookie, "If-None-Match": first.headers["etag"]})
        missing = client.get("/media/art/missing.png", headers=cookie)

        assert first.headers["cache-control"] == "private, no-cache"
        assert again.status_code == 304
        assert first.headers["etag"] == again.headers["etag"]
        assert again.headers["cache-control"] == "private, no-cache"
        assert "cache-control" not in missing.headers

    def test_a_revalidation_runs_the_visibility_check_again(self, media_client, image):
        from backend.models.media_restriction import MediaRestriction
        from backend.models.user import UserItem

        client, db = media_client
        app = _app_cover(db, "tool", image("app.png"))
        cookie = _logged_in_cookie(db, is_owner=False)
        etag = client.get("/media/art/app.png", headers={"Cookie": cookie}).headers["etag"]

        db.add(MediaRestriction(user_item_id=db.query(UserItem.id).scalar(), app_item_bundle_id=app.id))
        db.commit()
        revalidation = client.get("/media/art/app.png", headers={"Cookie": cookie, "If-None-Match": etag})

        assert revalidation.status_code == 404
        assert "cache-control" not in revalidation.headers

    @pytest.mark.parametrize("sent", ["{etag}", "W/{etag}", '"stale", {etag}', "*"])
    def test_a_matching_if_none_match_is_a_bodyless_304_for_the_owner(self, media_client, image, sent):
        client, db = media_client
        image("owned.png")
        cookie = {"Cookie": _logged_in_cookie(db)}
        etag = client.get("/media/art/owned.png", headers=cookie).headers["etag"]

        resp = client.get("/media/art/owned.png", headers={**cookie, "If-None-Match": sent.format(etag=etag)})

        assert resp.status_code == 304
        assert resp.content == b""
        assert resp.headers["etag"] == etag
        assert resp.headers["cache-control"] == "private, no-cache"

    def test_a_non_matching_if_none_match_is_a_full_200(self, media_client, image):
        client, db = media_client
        image("owned.png")
        cookie = {"Cookie": _logged_in_cookie(db)}

        resp = client.get("/media/art/owned.png", headers={**cookie, "If-None-Match": '"stale"'})

        assert resp.status_code == 200
        assert resp.content == b"png"

    def test_a_changed_file_gets_a_new_etag_and_a_200(self, media_client, image):
        client, db = media_client
        path = image("owned.png")
        cookie = {"Cookie": _logged_in_cookie(db)}
        etag = client.get("/media/art/owned.png", headers=cookie).headers["etag"]

        path.write_bytes(b"a longer replacement body")
        resp = client.get("/media/art/owned.png", headers={**cookie, "If-None-Match": etag})

        assert resp.status_code == 200
        assert resp.content == b"a longer replacement body"
        assert resp.headers["etag"] != etag

    @pytest.mark.parametrize("sent", ["{etag}", "*"])
    def test_a_capped_user_gets_404_for_a_hidden_file_despite_a_matching_if_none_match(self, media_client, image, sent):
        client, db = media_client
        _game_cover(db, "hidden", image("hidden.png"), "M")
        owner = {"Cookie": _logged_in_cookie(db)}
        etag = client.get("/media/art/hidden.png", headers=owner).headers["etag"]
        capped = {"Cookie": _logged_in_cookie(db, is_owner=False, max_content_rating="E")}

        resp = client.get("/media/art/hidden.png", headers={**capped, "If-None-Match": sent.format(etag=etag)})

        assert resp.status_code == 404
        assert "etag" not in resp.headers
        assert "cache-control" not in resp.headers

    def test_every_kind_of_visible_owner_is_served(self, media_client, image):
        _, db = media_client
        game = _game_cover(db, "seen", image("game.png"), "E")
        _app_cover(db, "tool", image("app.png"))
        files = {"file": image("shot.png"), "item_cover": image("item.png"), "bundle_cover": image("b.png")}
        _media(db, "shots", game=game, **files)

        responses = self._get(media_client, "game.png", "app.png", "shot.png", "item.png", "b.png")

        assert [r.status_code for r in responses] == [200] * 5

    def test_a_file_shared_by_a_hidden_and_a_visible_row_is_served(self, media_client, image):
        _, db = media_client
        shared = image("shared.png")
        _game_cover(db, "hidden", shared, "M")
        _game_cover(db, "seen", shared, "E")

        assert [r.status_code for r in self._get(media_client, "shared.png")] == [200]

    def test_a_row_stored_with_another_spelling_of_the_path_still_owns_it(self, media_client, image):
        _, db = media_client
        cover = image("spelled 100%_a.png")
        _game_cover(db, "seen", cover.parent / "x" / ".." / cover.name, "E")

        assert [r.status_code for r in self._get(media_client, "spelled 100%25_a.png")] == [200]

    def test_a_same_named_file_of_a_visible_game_does_not_expose_a_hidden_one(self, media_client, image, tmp_path):
        client, db = media_client
        hidden = image("cover.png")
        other = tmp_path / "library" / "other" / "cover.png"
        other.parent.mkdir()
        other.write_bytes(b"png")
        _game_cover(db, "hidden", hidden, "M")
        _game_cover(db, "seen", other.resolve(), "E")

        assert [r.status_code for r in self._get(media_client, "cover.png")] == [404]

    def test_the_owner_is_served_hidden_and_unowned_files(self, media_client, image):
        _, db = media_client
        _game_cover(db, "hidden", image("hidden.png"), "M")
        image("unowned.png")

        responses = self._get(media_client, "hidden.png", "unowned.png", is_owner=True)

        assert [r.status_code for r in responses] == [200, 200]


class TestBlankLibraryPath:
    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_503_and_nothing_is_served_from_the_working_directory(self, media_client, tmp_path, monkeypatch, value):
        import backend.service.utils.settings as settings_state

        client, db = media_client
        monkeypatch.chdir(tmp_path)
        monkeypatch.setitem(settings_state._state, "LIBRARY_PATH", value)

        resp = client.get("/media/outside.txt", headers={"Cookie": _logged_in_cookie(db)})

        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"] == "LIBRARY_PATH is not configured."
        assert "cache-control" not in resp.headers


@pytest.fixture
def spa(media_client, tmp_path, monkeypatch):
    """A temporary frontend dist. media_client's outside.txt sits beside it and
    is the secret that must never be served."""
    import backend.main as main_module

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_bytes(b"<html>index</html>")
    (dist / "assets" / "app.js").write_bytes(b"console.log(1)")
    monkeypatch.setattr(main_module, "frontend_dist", dist)
    client, _ = media_client
    return client, dist


def _assert_refused(resp, secret: bytes = b"secret"):
    assert resp.status_code == 404, resp.text
    assert secret not in resp.content
    assert b"index" not in resp.content


class TestSpaFallback:
    def test_a_refusal_reaches_the_audit_log(self, spa, monkeypatch):
        from backend.tests.test_audit_logging import _capture

        client, _ = spa
        parent, handler = _capture(monkeypatch)
        try:
            _assert_refused(client.get("/C:outside.txt"))
        finally:
            parent.removeHandler(handler)

        lines = [r.getMessage() for r in handler.records if r.name == "backend.audit"]
        assert lines == ["Refused unsafe frontend path 'C:outside.txt'"]

    def test_asset_inside_dist_is_served(self, spa):
        client, _ = spa

        resp = client.get("/assets/app.js")

        assert resp.status_code == 200, resp.text
        assert resp.content == b"console.log(1)"

    @pytest.mark.parametrize(
        "path",
        ["/", "/software", "/software/games/doom/", "/assets", "/api/v1/absent", "/api/v1/absent:x//y"],
    )
    def test_a_path_that_is_not_a_file_gets_index(self, spa, path):
        client, _ = spa

        resp = client.get(path)

        assert resp.status_code == 200, resp.text
        assert resp.content == b"<html>index</html>"

    # TestClient percent decodes twice where a real server decodes once. Three
    # layers here are what a server hands the route for a double encoded request.
    @pytest.mark.parametrize(
        "path",
        [
            "/%2e%2e%2foutside.txt",
            "/assets/%2e%2e/%2e%2e/outside.txt",
            "/api/%2e%2e/%2e%2e/outside.txt",
            "/%252e%252e%252foutside.txt",
            "/%25252e%25252e%25252foutside.txt",
            "/..\\outside.txt",
            "/..%5coutside.txt",
            "/%5C%5Cattacker%5Cshare%5Coutside.txt",  # \\attacker\share
            "/%2F%2Fattacker%2Fshare%2Foutside.txt",  # //attacker/share
            "/C:%5Coutside.txt",  # drive absolute
            "/C:outside.txt",  # drive relative
            "/%00",
            "/assets/app.js%00",
            "/assets/app.js%252500",
        ],
    )
    def test_unsafe_path_is_404(self, spa, path):
        client, _ = spa

        _assert_refused(client.get(path))

    def test_absolute_path_to_a_real_file_is_404(self, spa, tmp_path):
        client, _ = spa
        secret = tmp_path / "outside.txt"

        # With its drive letter (Windows) and as a rooted path without one.
        for target in (secret.as_posix(), secret.as_posix().removeprefix(secret.drive)):
            _assert_refused(client.get(f"/{quote(target, safe='')}"))

    def test_symlink_out_of_dist_is_404(self, spa, tmp_path):
        from backend.tests.test_game_items import _symlink_or_skip

        client, dist = spa
        _symlink_or_skip(dist / "leak.txt", tmp_path / "outside.txt")
        _symlink_or_skip(dist / "linked", tmp_path / "library")

        _assert_refused(client.get("/leak.txt"))
        _assert_refused(client.get("/linked/cover.png"), b"png-bytes")

    @pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
    def test_junction_out_of_dist_is_404(self, spa, tmp_path):
        import _winapi

        client, dist = spa
        _winapi.CreateJunction(str(tmp_path / "library"), str(dist / "linked"))

        _assert_refused(client.get("/linked/cover.png"), b"png-bytes")


def _client_for_peach_env(monkeypatch, value):
    """A client on a second copy of backend/main.py, since the app reads PEACH_ENV when it is built."""
    from fastapi.testclient import TestClient

    import backend.main as main_module

    if value is None:
        monkeypatch.delenv("PEACH_ENV", raising=False)
    else:
        monkeypatch.setenv("PEACH_ENV", value)
    spec = importlib.util.spec_from_file_location("main_under_test", main_module.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return TestClient(_with_client_ip(module.app, "127.0.0.1"), base_url="http://localhost")


@pytest.mark.usefixtures("media_client")
class TestApiDocs:
    @pytest.mark.parametrize("value", [None, "production"])
    def test_schema_and_docs_are_404_outside_development(self, monkeypatch, value):
        client = _client_for_peach_env(monkeypatch, value)

        for path in ("/api/openapi.json", "/api/docs", "/api/docs/", "/api/redoc"):
            assert client.get(path).status_code == 404, path

    def test_schema_and_docs_are_served_in_development(self, monkeypatch):
        client = _client_for_peach_env(monkeypatch, "development")

        schema = client.get("/api/openapi.json")
        assert schema.status_code == 200, schema.text
        assert "/api/v1/health" in schema.json()["paths"]
        for path in ("/api/docs", "/api/redoc"):
            resp = client.get(path)
            assert resp.status_code == 200, resp.text
            # The SPA fallback also answers 200, so check this is a docs page.
            assert "/api/openapi.json" in resp.text, path
