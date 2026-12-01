"""Route-level tests for Environment CRUD (backend/api/routes/environments.py),
the live presence check computed by compute_environment_presence
(backend/service/environments/environments.py), and the consolidated health
aggregate endpoints now living in backend/api/routes/health.py.

Was test_platforms_routes.py, following platforms.py -> environments.py.
"""

import re
from pathlib import Path

import pytest

from backend.tests.test_game_items import _symlink_or_skip
from backend.tests.test_normalise_path import (  # noqa: F401, shared fixtures and helpers
    _configured_library_root,
    _no_configured_roots,
    app_root,
    protected_target,
    unc_no_disk,
)
from backend.tests.test_vm_provisioner import dos_root, footer_calls  # noqa: F401, shared fixtures


def _owner_user():
    from backend.models.user import UserItem

    return UserItem(id=1, name="Owner", is_owner=True)


def _no_permission_user():
    from backend.models.user import UserItem

    return UserItem(id=2, name="Guest", is_owner=False, can_manage_environment=False)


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
def client(mem_db_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import environments, health
    from backend.core.database import get_db
    from backend.core.dependencies import get_active_user

    app = FastAPI()
    app.include_router(environments.router)
    app.include_router(health.router)
    app.dependency_overrides[get_active_user] = _owner_user
    app.dependency_overrides[get_db] = lambda: mem_db_session

    with TestClient(app) as c:
        yield c, mem_db_session


def _make_environment(db, **overrides):
    from backend.models.environment import EnvironmentItem

    kwargs = dict(
        name="Win98 Box",
        platform="win98",
        emulator_slug="86box",
        slug="win98-box",
        working_image_path=None,
        base_image_path=None,
    )
    kwargs.update(overrides)
    environment = EnvironmentItem(**kwargs)
    db.add(environment)
    db.commit()
    db.refresh(environment)
    return environment


# ---------------------------------------------------------------------------
# CRUD through the real current routes
# ---------------------------------------------------------------------------


class TestListAndGetEnvironment:
    def test_list_returns_live_presence_not_a_stale_flag(self, client):
        c, db = client
        # No working/base image paths present, so is_present must be computed
        # False live, there is no persisted column to fall back on anymore.
        _make_environment(db)

        resp = c.get("/api/v1/environment-items")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["is_present"] is False

    def test_get_by_id_returns_live_presence(self, client, tmp_path):
        c, db = client
        base_image = tmp_path / "base.img"
        base_image.write_bytes(b"x" * 512)
        environment = _make_environment(
            db,
            base_image_path=str(base_image),
            working_image_path=str(tmp_path / "missing-working.img"),
        )

        resp = c.get(f"/api/v1/environment-items/{environment.id}")

        assert resp.status_code == 200
        assert resp.json()["is_present"] is False

    def test_get_unknown_id_is_404(self, client):
        c, _ = client
        resp = c.get("/api/v1/environment-items/999")
        assert resp.status_code == 404


class TestListWithPlatformParam:
    """?platform=<value> on GET /api/v1/environment-items computes a per-row
    launch_blocked_reason for the Environment picker (EnvironmentField.tsx).
    There is no platform compatibility rule and the param never filters rows:
    only presence, provisioning and installed state block a candidate."""

    def _present_win98_environment(self, db, tmp_path, **overrides):
        working_image = tmp_path / "working.img"
        working_image.write_bytes(b"x" * 1024)
        base_image = tmp_path / "base.img"
        base_image.write_bytes(b"x" * 1024)
        kwargs = dict(
            working_image_path=str(working_image),
            base_image_path=str(base_image),
        )
        kwargs.update(overrides)
        return _make_environment(db, **kwargs)

    def test_no_platform_param_leaves_reason_null(self, client):
        c, db = client
        _make_environment(db)

        resp = c.get("/api/v1/environment-items")

        assert resp.status_code == 200
        assert resp.json()[0]["launch_blocked_reason"] is None

    def test_other_platform_environment_is_a_selectable_candidate(self, client, tmp_path):
        c, db = client
        from datetime import datetime, timezone

        self._present_win98_environment(db, tmp_path, platform="win98", installed_at=datetime.now(timezone.utc))

        resp = c.get("/api/v1/environment-items?platform=winxp")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["is_present"] is True
        assert body[0]["launch_blocked_reason"] is None

    def test_old_era_param_is_rejected(self, client):
        c, db = client
        _make_environment(db)

        resp = c.get("/api/v1/environment-items?era=win98")

        assert resp.status_code == 422
        assert "platform" in resp.json()["detail"]

    def test_not_present(self, client):
        c, db = client
        # No working/base image paths on disk: is_present is False, and platform
        # matches the query, so the reason must come from the presence check,
        # not evaluate_launch_readiness (which never sees a not-present row).
        _make_environment(db, platform="win98")

        resp = c.get("/api/v1/environment-items?platform=win98")

        assert resp.status_code == 200
        body = resp.json()
        assert body[0]["is_present"] is False
        assert body[0]["launch_blocked_reason"] == "environment_not_present"

    def test_not_installed(self, client, tmp_path):
        c, db = client
        # Present on disk (both images valid) but installed_at was never set,
        # win98 has a real install step (unlike dos), so this must fall
        # through to evaluate_launch_readiness's environment_not_installed.
        self._present_win98_environment(db, tmp_path, platform="win98", installed_at=None)

        resp = c.get("/api/v1/environment-items?platform=win98")

        assert resp.status_code == 200
        body = resp.json()
        assert body[0]["is_present"] is True
        assert body[0]["launch_blocked_reason"] == "environment_not_installed"

    def test_selectable_when_matched_present_and_installed(self, client, tmp_path):
        c, db = client
        from datetime import datetime, timezone

        self._present_win98_environment(db, tmp_path, platform="win98", installed_at=datetime.now(timezone.utc))

        resp = c.get("/api/v1/environment-items?platform=win98")

        assert resp.status_code == 200
        body = resp.json()
        assert body[0]["is_present"] is True
        assert body[0]["launch_blocked_reason"] is None


class TestCreateEnvironment:
    def test_rejects_non_pc_platform(self, client):
        c, _ = client
        resp = c.post(
            "/api/v1/environment-items",
            json={"name": "PS1 Box", "platform": "ps1", "emulator_slug": "duckstation"},
        )
        assert resp.status_code == 422
        assert "PC platforms" in resp.json()["detail"]

    def test_rejects_nonexistent_base_image_path(self, client, tmp_path):
        c, _ = client
        resp = c.post(
            "/api/v1/environment-items",
            json={
                "name": "Win98 Box",
                "platform": "win98",
                "emulator_slug": "86box",
                "base_image_path": str(tmp_path / "missing.img"),
            },
        )
        assert resp.status_code == 400
        assert "does not exist" in resp.json()["detail"]

    def test_successful_create_auto_slugs(self, client, tmp_path):
        c, db = client
        base_image = tmp_path / "base.img"
        working_image = tmp_path / "working.img"
        base_image.write_bytes(b"b" * 1024)
        working_image.write_bytes(b"w" * 1024)

        # Both image paths are provided so create_environment_item's auto-provisioning
        # branch (triggered only when working_image_path is absent) never
        # fires, keeps this test hermetic instead of touching vm/86box code.
        resp = c.post(
            "/api/v1/environment-items",
            json={
                "name": "Fresh Win98 Box",
                "platform": "win98",
                "emulator_slug": "86box",
                "base_image_path": str(base_image),
                "working_image_path": str(working_image),
            },
        )

        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["slug"]

        from backend.models.environment import EnvironmentItem

        assert db.get(EnvironmentItem, body["id"]) is not None

    def test_requires_can_manage_environment_permission(self, client):
        c, _ = client
        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user

        resp = c.post(
            "/api/v1/environment-items",
            json={"name": "Win98 Box", "platform": "win98", "emulator_slug": "86box"},
        )
        assert resp.status_code == 403


class TestUpdateEnvironment:
    def test_unknown_id_is_404(self, client):
        c, _ = client
        resp = c.patch("/api/v1/environment-items/999", json={"name": "New Name"})
        assert resp.status_code == 404

    def test_rejects_switching_to_non_pc_platform(self, client):
        c, db = client
        environment = _make_environment(db)
        resp = c.patch(f"/api/v1/environment-items/{environment.id}", json={"platform": "ps1"})
        assert resp.status_code == 422

    def test_rejects_nonexistent_working_image_path(self, client, tmp_path):
        c, db = client
        environment = _make_environment(db)
        resp = c.patch(
            f"/api/v1/environment-items/{environment.id}",
            json={"working_image_path": str(tmp_path / "missing.img")},
        )
        assert resp.status_code == 400

    def test_successful_update_persists_change(self, client):
        c, db = client
        environment = _make_environment(db)
        resp = c.patch(f"/api/v1/environment-items/{environment.id}", json={"name": "Renamed Box"})
        assert resp.status_code == 200
        assert resp.json()["name"] == "Renamed Box"


class TestDeleteEnvironment:
    def test_delete_without_token_is_422(self, client):
        c, db = client
        environment = _make_environment(db)
        resp = c.delete(f"/api/v1/environment-items/{environment.id}")
        assert resp.status_code == 422  # confirmation_token is a required query param

    def test_delete_with_invalid_token_is_400(self, client):
        c, db = client
        environment = _make_environment(db)
        resp = c.delete(
            f"/api/v1/environment-items/{environment.id}",
            params={"confirmation_token": "not-a-real-token"},
        )
        assert resp.status_code == 400

    def test_confirm_delete_then_delete_removes_row(self, client):
        c, db = client
        environment = _make_environment(db)
        env_id = environment.id

        token_resp = c.post(f"/api/v1/environment-items/{env_id}/confirm-delete")
        assert token_resp.status_code == 200, token_resp.text
        token = token_resp.json()["confirmation_token"]

        del_resp = c.delete(f"/api/v1/environment-items/{env_id}", params={"confirmation_token": token})
        assert del_resp.status_code == 200, del_resp.text
        assert del_resp.json() == {"skipped_file_count": 0}

        from backend.models.environment import EnvironmentItem

        assert db.get(EnvironmentItem, env_id) is None

    @pytest.mark.parametrize(
        "name,skipped",
        [
            ("emulators/86box/vms/win98-box/disk.vhd", 0),
            ("library/system/os/dos/dos.img", 1),
            ("../outside.img", 1),
            (".env", 1),
            ("emulators/86box/vms/../outside-vms.img", 1),
        ],
    )
    def test_delete_removes_only_an_image_inside_the_vm_folder(self, client, app_root, name, skipped):  # noqa: F811
        from backend.models.environment import EnvironmentItem

        c, db = client
        image = (app_root / name).resolve()
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"image")
        environment = _make_environment(db, working_image_path=str(app_root / name))
        env_id = environment.id
        token = c.post(f"/api/v1/environment-items/{env_id}/confirm-delete").json()["confirmation_token"]

        resp = c.delete(f"/api/v1/environment-items/{env_id}", params={"confirmation_token": token})

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"skipped_file_count": skipped}
        assert image.exists() is bool(skipped)
        assert db.get(EnvironmentItem, env_id) is None

    def test_requires_can_manage_environment_permission(self, client):
        c, db = client
        environment = _make_environment(db)
        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user

        resp = c.post(f"/api/v1/environment-items/{environment.id}/confirm-delete")
        assert resp.status_code == 403


class TestAppOwnedPaths:
    @pytest.mark.parametrize("field", ["base_image_path", "working_image_path"])
    def test_create_and_update_refuse_an_app_owned_image(self, client, protected_target, field):  # noqa: F811
        from backend.models.environment import EnvironmentItem

        c, db = client
        body = {"name": "Win98 Box", "platform": "win98", "emulator_slug": "86box", field: protected_target}
        created = c.post("/api/v1/environment-items", json=body)
        assert db.query(EnvironmentItem).count() == 0
        environment = _make_environment(db)
        updated = c.patch(f"/api/v1/environment-items/{environment.id}", json={field: protected_target})

        for resp in (created, updated):
            assert resp.status_code == 422, resp.text
            assert resp.json() == {"detail": "This path cannot be used."}
        db.refresh(environment)
        assert getattr(environment, field) is None

    @pytest.mark.parametrize("field", ["config_path", "working_image_path", "base_image_path"])
    def test_launch_refuses_a_stored_app_owned_path(self, protected_target, field):  # noqa: F811
        import asyncio
        from pathlib import Path

        from fastapi import HTTPException

        from backend.service.launch import coordinator
        from backend.service.launch.launch_spec import LaunchSpec

        spec = LaunchSpec(slug="box86", platform="win98", **{field: Path(protected_target)})

        with pytest.raises(HTTPException) as caught:
            asyncio.run(coordinator.launch(spec, db=None))

        assert caught.value.status_code == 422


class TestUncImagePaths:
    ROOT = "\\\\nas\\share\\library"

    @pytest.mark.parametrize("field", ["base_image_path", "working_image_path"])
    def test_create_and_update_refuse_unc_outside_a_library_root(self, client, monkeypatch, field):
        from backend.models.environment import EnvironmentItem

        c, db = client
        _configured_library_root(monkeypatch, self.ROOT)
        outside = "\\\\nas\\other\\win98.vhd"
        body = {"name": "Win98 Box", "platform": "win98", "emulator_slug": "86box", field: outside}
        created = c.post("/api/v1/environment-items", json=body)
        assert db.query(EnvironmentItem).count() == 0
        environment = _make_environment(db)
        updated = c.patch(f"/api/v1/environment-items/{environment.id}", json={field: outside})

        for resp in (created, updated):
            assert resp.status_code == 400, resp.text
            assert resp.json() == {"detail": "UNC network paths are not allowed."}

    def test_create_and_update_accept_unc_under_a_library_root(self, client, monkeypatch, unc_no_disk):  # noqa: F811
        c, _ = client
        _configured_library_root(monkeypatch, self.ROOT)
        for name in ("exists", "is_file"):
            real = getattr(Path, name)

            def _present(path, *args, _real=real, **kwargs):
                return str(path).replace("\\", "/").startswith("//") or _real(path, *args, **kwargs)

            monkeypatch.setattr(Path, name, _present)
        body = {
            "name": "Win98 Box",
            "platform": "win98",
            "emulator_slug": "86box",
            "working_image_path": self.ROOT + "\\os\\win98.vhd",
        }

        created = c.post("/api/v1/environment-items", json=body)
        assert created.status_code == 201, created.text
        updated = c.patch(
            f"/api/v1/environment-items/{created.json()['id']}",
            json={"base_image_path": self.ROOT + "\\os\\win98.iso"},
        )

        assert updated.status_code == 200, updated.text

    @pytest.mark.parametrize("field", ["working_image_path", "base_image_path"])
    def test_launch_refuses_a_stored_unc_image_outside_a_library_root(self, monkeypatch, field):
        import asyncio

        from fastapi import HTTPException

        from backend.service.launch import coordinator
        from backend.service.launch.launch_spec import LaunchSpec
        from backend.service.media.file_access import PATH_REJECTED

        _no_configured_roots(monkeypatch)
        spec = LaunchSpec(slug="box86", platform="win98", **{field: Path("//attacker/share/x.vhd")})

        with pytest.raises(HTTPException) as caught:
            asyncio.run(coordinator.launch(spec, db=None))

        assert (caught.value.status_code, caught.value.detail) == (422, PATH_REJECTED)


URL = "/api/v1/environment-items"
REJECTED = {"detail": "This path cannot be used."}


def _body(**overrides):
    return {"name": "Win98 Box", "platform": "win98", "emulator_slug": "86box", **overrides}


def _image(path: Path) -> str:
    """Write a stand-in disk image and return it as the server stores it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 1024)
    return str(path.resolve())


def _beside(image: str) -> str:
    return str(Path(image).parent / "86box.cfg")


class TestEnvironmentSlug:
    @pytest.mark.parametrize(
        "slug",
        [
            "a/b",
            "a\\b",
            "..",
            "x/../other-slug",
            "c:win98",
            "/etc/win98",
            "C:\\vms\\win98",
            "",
            "a" + "-" * 2 + "b",
            "-a",
            "Win98",
            "win98\n",
            "a" * 65,
        ],
    )
    def test_create_and_update_refuse_a_slug_that_is_not_plain(self, client, slug):
        from backend.models.environment import EnvironmentItem

        c, db = client
        environment = _make_environment(db)
        created = c.post(URL, json=_body(slug=slug))
        updated = c.patch(f"{URL}/{environment.id}", json={"slug": slug})

        assert (created.status_code, updated.status_code) == (422, 422)
        assert db.query(EnvironmentItem).count() == 1
        db.refresh(environment)
        assert environment.slug == "win98-box"

    def test_update_accepts_a_plain_slug_and_refuses_a_null_one(self, client):
        c, db = client
        environment = _make_environment(db)
        url = f"{URL}/{environment.id}"

        assert c.patch(url, json={"slug": "a" * 64}).status_code == 200
        assert c.patch(url, json={"slug": None}).status_code == 422
        assert c.patch(url, json={"name": "Renamed"}).json()["slug"] == "a" * 64

    def test_create_and_update_refuse_a_duplicate_slug(self, client, tmp_path):
        from backend.models.environment import EnvironmentItem

        c, db = client
        _make_environment(db)
        other = _make_environment(db, name="Other", slug="other-box")
        body = _body(slug="win98-box", working_image_path=_image(tmp_path / "disk.vhd"))

        created = c.post(URL, json=body)
        updated = c.patch(f"{URL}/{other.id}", json={"slug": "win98-box"})

        for resp in (created, updated):
            assert (resp.status_code, resp.json()) == (409, {"detail": "Environment slug already exists."})
        assert db.query(EnvironmentItem).count() == 2
        db.refresh(other)
        assert other.slug == "other-box"

    def test_generated_slugs_are_plain_and_bounded(self, client, tmp_path):
        from backend.models.environment import SLUG_MAX_LENGTH
        from backend.service.utils.slug_generator import PLAIN_SLUG_PATTERN

        c, _ = client
        body = _body(name="Windows 98 - " + "gaming " * 20, working_image_path=_image(tmp_path / "disk.vhd"))

        first, second = (c.post(URL, json=body).json()["slug"] for _ in range(2))

        assert first.startswith("windows-98-gaming-")
        assert second == f"{first}-2"
        assert len(second) <= SLUG_MAX_LENGTH
        for slug in (first, second):
            assert re.fullmatch(PLAIN_SLUG_PATTERN, slug)


class TestDerivedConfigPath:
    @pytest.mark.parametrize("name", ["emulators/86box/vms/win98-box/disk.vhd", "library/images/win98.vhd"])
    def test_config_path_sits_beside_the_image(self, client, app_root, name):  # noqa: F811
        c, _ = client
        image = _image(app_root / name)

        resp = c.post(URL, json=_body(working_image_path=image))

        assert resp.status_code == 201, resp.text
        assert resp.json()["config_path"] == _beside(image)

    def test_dos_has_no_config_path(self, client, tmp_path):
        c, _ = client
        body = _body(platform="dos", emulator_slug="dosbox-x", working_image_path=_image(tmp_path / "c.img"))

        refused = c.post(URL, json={**body, "config_path": _beside(body["working_image_path"])})
        created = c.post(URL, json=body)

        assert (refused.status_code, refused.json()) == (422, REJECTED)
        assert created.status_code == 201, created.text
        assert created.json()["config_path"] is None

    def test_create_and_update_refuse_a_differing_value_and_accept_an_equal_one(self, client, tmp_path):
        from backend.models.environment import EnvironmentItem

        c, db = client
        image = _image(tmp_path / "vm" / "disk.vhd")
        body = _body(working_image_path=image)
        custom = str(tmp_path / "vm" / "custom.cfg")

        refused = c.post(URL, json={**body, "config_path": custom})
        without_image = c.post(URL, json=_body(config_path=custom))
        assert db.query(EnvironmentItem).count() == 0
        created = c.post(URL, json={**body, "config_path": _beside(image)})
        assert created.status_code == 201, created.text
        url = f"{URL}/{created.json()['id']}"
        refused_update = c.patch(url, json={"config_path": custom})
        accepted = c.patch(url, json={"name": "Renamed", "config_path": _beside(image)})

        for resp in (refused, without_image, refused_update):
            assert (resp.status_code, resp.json()) == (422, REJECTED)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["config_path"] == _beside(image)

    def test_a_changed_image_path_recomputes_it(self, client, tmp_path):
        c, _ = client
        first = _image(tmp_path / "first" / "disk.vhd")
        second = _image(tmp_path / "second" / "disk.vhd")
        url = f"{URL}/{c.post(URL, json=_body(working_image_path=first)).json()['id']}"

        stale = c.patch(url, json={"working_image_path": second, "config_path": _beside(first)})
        moved = c.patch(url, json={"working_image_path": second})
        cleared = c.patch(url, json={"working_image_path": None})

        assert stale.status_code == 422
        assert moved.json()["config_path"] == _beside(second)
        assert cleared.json()["config_path"] is None

    def test_a_rename_leaves_a_stored_custom_value_alone(self, client, tmp_path):
        c, db = client
        image = _image(tmp_path / "disk.vhd")
        custom = str(tmp_path / "custom.cfg")
        environment = _make_environment(db, working_image_path=image, config_path=custom)

        resp = c.patch(f"{URL}/{environment.id}", json={"name": "Renamed", "config_path": None})

        assert resp.status_code == 200, resp.text
        assert resp.json()["config_path"] == custom

    def test_a_config_path_that_links_to_an_app_file_is_refused(self, client, app_root, tmp_path):  # noqa: F811
        from backend.models.environment import EnvironmentItem

        c, db = client
        image = _image(tmp_path / "vm" / "disk.vhd")
        _symlink_or_skip(tmp_path / "vm" / "86box.cfg", app_root / ".env")

        resp = c.post(URL, json=_body(working_image_path=image))

        assert (resp.status_code, resp.json()) == (422, REJECTED)
        assert db.query(EnvironmentItem).count() == 0

    @pytest.mark.parametrize("builder", ["environment", "entity"])
    def test_launch_uses_the_derived_value_over_a_stored_one(self, tmp_path, builder):
        from types import SimpleNamespace

        from backend.models.environment import EnvironmentItem
        from backend.service.launch import coordinator

        image = _image(tmp_path / "vm" / "disk.vhd")
        stored = str(tmp_path / "elsewhere" / "custom.cfg")
        environment = EnvironmentItem(**_body(working_image_path=image, config_path=stored))
        profile = SimpleNamespace(
            id=1,
            user_item_id=1,
            emulator_slug="86box",
            enable_networking=False,
            enable_dgvoodoo2=False,
            use_drive=False,
            launch_commands=None,
            container_enabled=None,
        )

        if builder == "environment":
            spec = coordinator._build_spec_for_environment(environment, profile)
        else:
            entity = SimpleNamespace(
                platform="win98",
                launch_commands=None,
                disc_paths=[],
                collection_id=1,
                launch_review_flagged=False,
                source_type="game",
            )
            spec = coordinator._build_spec_for_entity(entity, profile, environment, None, "game.iso")

        assert spec.config_path == Path(_beside(image))
        assert spec.vm_dir == Path(image).parent
        assert environment.config_path == stored


@pytest.fixture
def box86_vm(tmp_path, monkeypatch, footer_calls):  # noqa: F811
    """Stub the 86Box install so create provisions under tmp_path. Returns the VM folder used by _body()."""
    import backend.service.utils.vm.provisioner as provisioner_mod

    binary = Path(_image(tmp_path / "86Box.exe"))
    monkeypatch.setattr(provisioner_mod, "get_install_path", lambda _: binary)
    monkeypatch.setattr(provisioner_mod, "get_86box_rom_path", lambda _: tmp_path / "roms")
    return tmp_path / "emulators" / "86box" / "vms" / "win98-box"


class TestCreateProvisioning:
    @pytest.mark.parametrize("disk_name", ["disk.vhd", "disk.img"])
    def test_an_explicit_slug_on_an_existing_disk_is_a_409(self, client, box86_vm, disk_name):
        from backend.models.environment import EnvironmentItem

        c, db = client
        disk = Path(_image(box86_vm / disk_name))

        resp = c.post(URL, json=_body(slug="win98-box"))

        assert resp.status_code == 409, resp.text
        assert "A disk already exists" in resp.json()["detail"]
        assert disk.read_bytes() == b"x" * 1024
        assert [p.name for p in box86_vm.iterdir()] == [disk_name]
        assert db.query(EnvironmentItem).count() == 0

    @pytest.mark.parametrize("disk_name", ["disk.vhd", "disk.img"])
    def test_an_auto_slug_skips_a_folder_that_holds_a_disk(self, client, box86_vm, disk_name):
        c, _ = client
        disk = Path(_image(box86_vm / disk_name))

        resp = c.post(URL, json=_body())

        assert resp.status_code == 201, resp.text
        assert resp.json()["slug"] == "win98-box-2"
        assert [p.name for p in box86_vm.iterdir()] == [disk_name]
        assert disk.read_bytes() == b"x" * 1024

    @pytest.mark.parametrize("field", ["working_image_path", "base_image_path"])
    def test_an_unsupported_extension_is_a_422_listing_the_accepted_ones(self, client, box86_vm, tmp_path, field):
        from backend.models.environment import EnvironmentItem

        c, db = client
        image = tmp_path / "installed.raw"
        image.write_bytes(b"\x00" * 510 + b"\x55\xaa")

        resp = c.post(URL, json=_body(**{field: str(image)}))

        detail = "Unsupported disk image extension '.raw'. Accepted: .img, .vhd."
        assert (resp.status_code, resp.json()) == (422, {"detail": detail})
        assert db.query(EnvironmentItem).count() == 0
        assert not box86_vm.exists()

    def test_a_retry_after_a_failed_provisioning_succeeds(self, client, box86_vm, monkeypatch):
        import backend.service.utils.vm.provisioner as provisioner_mod
        from backend.models.environment import EnvironmentItem

        c, db = client

        def _fail(*args, **kwargs):
            raise OSError("config write failed")

        with monkeypatch.context() as patched:
            patched.setattr(provisioner_mod, "patch_ini", _fail)
            failed = c.post(URL, json=_body())
        assert failed.status_code == 500, failed.text
        assert list(box86_vm.iterdir()) == []
        assert db.query(EnvironmentItem).count() == 0

        retried = c.post(URL, json=_body())

        assert retried.status_code == 201, retried.text
        assert sorted(p.name for p in box86_vm.iterdir()) == ["86box.cfg", "disk.vhd"]


DOS_BODY = {"name": "DOS", "platform": "dos", "emulator_slug": "dosbox-x"}


class TestCreateDosEnvironment:
    def test_create_with_no_image_makes_one_at_the_derived_path(self, client, dos_root):  # noqa: F811
        c, _ = client

        resp = c.post(URL, json=DOS_BODY)

        assert resp.status_code == 201, resp.text
        image = dos_root / "dos.img"
        assert (resp.json()["working_image_path"], resp.json()["config_path"]) == (str(image), None)
        assert image.is_file()

    def test_an_occupied_derived_path(self, client, dos_root):  # noqa: F811
        """409 for an explicit slug, the next free name for an auto one."""
        from backend.models.environment import EnvironmentItem

        c, db = client
        existing = Path(_image(dos_root / "dos.img"))

        refused = c.post(URL, json={**DOS_BODY, "slug": "dos"})
        assert db.query(EnvironmentItem).count() == 0
        created = c.post(URL, json=DOS_BODY)

        assert refused.status_code == 409, refused.text
        assert created.status_code == 201, created.text
        assert created.json()["slug"] == "dos-2"
        assert created.json()["working_image_path"] == str(dos_root / "dos-2.img")
        assert existing.read_bytes() == b"x" * 1024


class TestSeededDosEnvironment:
    def test_it_seeds_without_an_image_and_shows_missing(self, client, tmp_path, monkeypatch):
        import backend.core.settings as settings_mod
        from backend.core.startup_seed import _seed_default_profiles, _seed_dosbox_environments
        from backend.service.utils import emulator_catalog

        c, db = client
        monkeypatch.setattr(settings_mod, "get_base_path", lambda: tmp_path)
        monkeypatch.setattr(emulator_catalog, "get_install_path", lambda slug: tmp_path)

        assert _seed_default_profiles(db) and _seed_dosbox_environments(db)
        db.commit()

        [row] = c.get(URL).json()
        assert (row["slug"], row["is_present"]) == ("dos", False)
        reasons = [c.get(URL, params={"platform": p}).json()[0]["launch_blocked_reason"] for p in ("dos", "win98")]
        assert reasons == [None, "environment_not_present"]
        assert not (tmp_path / "library").exists()


class TestUpdateImagePaths:
    def test_only_a_changed_image_path_is_validated(self, client, app_root):  # noqa: F811
        c, db = client
        # Stored before the app-owned rule: refused if newly submitted.
        stored = str((app_root / ".env").resolve())
        environment = _make_environment(
            db, working_image_path=stored, base_image_path=stored, config_path=_beside(stored)
        )
        url = f"{URL}/{environment.id}"
        resent = {"working_image_path": stored, "base_image_path": stored, "config_path": _beside(stored)}

        renamed = c.patch(url, json={"name": "Renamed", **resent})
        app_owned = c.patch(url, json={"working_image_path": str(app_root / "database" / "data" / "peach1up.db")})
        missing = c.patch(url, json={"base_image_path": str(app_root / "library" / "missing.img")})

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Renamed"
        assert (app_owned.status_code, app_owned.json()) == (422, REJECTED)
        assert missing.status_code == 400
        db.refresh(environment)
        assert (environment.working_image_path, environment.base_image_path) == (stored, stored)


# ---------------------------------------------------------------------------
# compute_environment_presence, a live boolean check, nothing persisted.
# ---------------------------------------------------------------------------


class TestComputeEnvironmentPresence:
    def _env(self, **overrides):
        from backend.models.environment import EnvironmentItem

        kwargs = dict(name="Box", platform="win98", emulator_slug="86box")
        kwargs.update(overrides)
        return EnvironmentItem(**kwargs)

    def test_not_present_when_no_image_paths(self):
        from backend.service.environments.environments import compute_environment_presence

        environment = self._env(working_image_path=None, base_image_path=None)
        assert compute_environment_presence(environment) is False

    def test_present_when_working_and_base_present_and_valid(self, tmp_path):
        from backend.service.environments.environments import compute_environment_presence

        working = tmp_path / "working.img"
        base = tmp_path / "base.img"
        working.write_bytes(b"w" * 1024)
        base.write_bytes(b"b" * 1024)
        environment = self._env(working_image_path=str(working), base_image_path=str(base))
        assert compute_environment_presence(environment) is True

    def test_not_present_when_working_missing_but_base_present(self, tmp_path):
        from backend.service.environments.environments import compute_environment_presence

        base = tmp_path / "base.img"
        base.write_bytes(b"b" * 1024)
        environment = self._env(
            working_image_path=str(tmp_path / "missing-working.img"),
            base_image_path=str(base),
        )
        assert compute_environment_presence(environment) is False

    @pytest.mark.parametrize("base_name,present", [(None, True), ("missing-base.img", False)])
    def test_a_base_image_is_optional_but_a_configured_one_must_exist(self, tmp_path, base_name, present):
        from backend.service.environments.environments import compute_environment_presence

        working = tmp_path / "working.img"
        working.write_bytes(b"w" * 1024)
        base = str(tmp_path / base_name) if base_name else None
        environment = self._env(working_image_path=str(working), base_image_path=base)
        assert compute_environment_presence(environment) is present

    def test_not_present_when_working_image_fails_integrity_probe(self, tmp_path):
        from backend.service.environments.environments import compute_environment_presence

        working = tmp_path / "working.img"
        base = tmp_path / "base.img"
        working.write_bytes(b"")  # zero-byte -> fails _probe_image_integrity
        base.write_bytes(b"b" * 1024)
        environment = self._env(working_image_path=str(working), base_image_path=str(base))
        assert compute_environment_presence(environment) is False

    # A DOS Environment needs DOSBox-X and, like any other, its working image.

    @pytest.mark.parametrize(
        "installed,working,base,present",
        [
            (True, "c.img", None, True),
            (True, "c.img", "base.img", True),
            (True, "c.img", "missing-base.img", False),
            (True, "missing.img", None, False),
            (True, None, None, False),
            (False, "c.img", None, False),
        ],
    )
    def test_dos_platform_presence(self, tmp_path, monkeypatch, installed, working, base, present):
        from backend.service.environments.environments import compute_environment_presence
        from backend.service.utils import emulator_catalog

        binary = Path("/fake/dosbox-x") if installed else None
        monkeypatch.setattr(emulator_catalog, "get_install_path", lambda slug: binary)
        for name in ("c.img", "base.img"):
            (tmp_path / name).write_bytes(b"x" * 512)
        working_path, base_path = (str(tmp_path / name) if name else None for name in (working, base))
        environment = self._env(
            platform="dos", emulator_slug="dosbox-x", working_image_path=working_path, base_image_path=base_path
        )
        assert compute_environment_presence(environment) is present

    def test_system_environment_present_when_binary_installed(self, monkeypatch):
        from pathlib import Path
        from backend.service.environments import environments as env_svc
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_install_path", lambda slug: Path("/fake/duckstation"))
        environment = self._env(platform="ps1", emulator_slug="duckstation", is_system=True)
        assert env_svc.compute_environment_presence(environment) is True

    def test_system_environment_not_present_when_binary_not_installed(self, monkeypatch):
        from backend.service.environments import environments as env_svc
        from backend.service.utils import emulator_catalog

        monkeypatch.setattr(emulator_catalog, "get_install_path", lambda slug: None)
        environment = self._env(platform="ps1", emulator_slug="duckstation", is_system=True)
        assert env_svc.compute_environment_presence(environment) is False


# ---------------------------------------------------------------------------
# Consolidated health aggregate endpoints (backend/api/routes/health.py)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _empty_catalog(monkeypatch):
    """The environments/health bucket is what these tests care about; the
    emulator/BIOS/ROM-pack catalog is bundled config unrelated to it, so it's
    stubbed to empty rather than depending on the real catalog files."""
    from backend.service.utils import emulator_catalog

    monkeypatch.setattr(emulator_catalog, "load_catalog", lambda: [])
    monkeypatch.setattr(emulator_catalog, "load_bios_requirements", lambda: [])


class TestHealthSummaryEndpoint:
    def test_not_present_environment_excluded_from_present_count(self, client):
        c, db = client
        _make_environment(db)  # no image paths -> not present

        resp = c.get("/api/v1/health/summary")

        assert resp.status_code == 200
        body = resp.json()
        assert body["environments"] == {"total": 1, "present": 0}

    def test_response_includes_all_summary_sections(self, client):
        c, _ = client
        resp = c.get("/api/v1/health/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body.keys()) == {
            "environments",
            "library",
            "drives",
            "extensions",
            "emulators",
            "bios",
            "rom_packs",
        }

    def test_requires_can_manage_environment_permission(self, client):
        c, _ = client
        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _no_permission_user
        resp = c.get("/api/v1/health/summary")
        assert resp.status_code == 403


class TestHealthRecomputeAllEndpoint:
    def test_recomputes_presence_for_all_environments_without_persisting(self, client, tmp_path):
        c, db = client
        base = tmp_path / "base.img"
        working = tmp_path / "working.img"
        base.write_bytes(b"b" * 1024)
        working.write_bytes(b"w" * 1024)
        present_env = _make_environment(
            db,
            slug="a",
            base_image_path=str(base),
            working_image_path=str(working),
        )
        absent_env = _make_environment(db, slug="b")

        resp = c.post("/api/v1/health/recompute-all")

        assert resp.status_code == 200
        body = resp.json()
        assert body["checked"] == 2
        results_by_id = {r["id"]: r["is_present"] for r in body["results"]}
        assert results_by_id == {present_env.id: True, absent_env.id: False}


class TestStorageStatsEndpoint:
    def test_sums_os_image_bytes_from_environments(self, client, tmp_path):
        c, db = client
        working = tmp_path / "working.img"
        working.write_bytes(b"w" * 2048)
        _make_environment(db, working_image_path=str(working), base_image_path=None)

        resp = c.get("/api/v1/health/storage-stats")

        assert resp.status_code == 200
        body = resp.json()
        assert body["os_images_bytes"] == 2048
        assert body["drive_images_bytes"] == 0
        assert body["emulator_binaries_bytes"] == 0
