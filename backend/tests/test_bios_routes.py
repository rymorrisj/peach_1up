"""Route-level tests for POST /api/v1/bios/{slug}/place.

bios_requirements.toml is loaded once at import time via a module-level
cached path, so patching get_base_path alone does not redirect it.
load_bios_requirements is patched directly to return one fixed entry, and
get_base_path is patched in both bios.py and emulator_catalog.py
(check_bios_presence calls it independently) so bios_path lands under
tmp_path.
"""

import pytest

from backend.tests.test_game_items import _symlink_or_skip
from backend.tests.test_normalise_path import app_root, protected_target  # noqa: F401, shared fixtures


def _owner_user():
    from backend.models.user import UserItem

    return UserItem(id=1, name="Owner", is_owner=True)


def _non_admin_user():
    from backend.models.user import UserItem

    return UserItem(id=2, name="Guest", is_owner=False, is_admin=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import bios
    from backend.core.dependencies import get_active_user
    from backend.service.utils import emulator_catalog

    fake_entry = {
        "slug": "ps1-bios",
        "name": "PS1 BIOS",
        "bios_group": "ps1",
        "bios_path": "test-bios",
        "guidance_text": "Place your BIOS.",
        "guidance_url": "https://example.invalid",
        "required": True,
    }
    monkeypatch.setattr(bios, "load_bios_requirements", lambda: [fake_entry])
    monkeypatch.setattr(bios, "get_base_path", lambda: tmp_path)
    monkeypatch.setattr(emulator_catalog, "get_base_path", lambda: tmp_path)

    app = FastAPI()
    app.include_router(bios.router)
    app.dependency_overrides[get_active_user] = _owner_user

    with TestClient(app) as c:
        yield c, tmp_path


class TestPlaceRoute:
    def test_unknown_slug_is_404(self, client):
        c, _ = client
        resp = c.post("/api/v1/bios/not-a-slug/place", data={"source_path": "/tmp"})
        assert resp.status_code == 404

    def test_neither_source_nor_files_is_400(self, client):
        c, _ = client
        resp = c.post("/api/v1/bios/ps1-bios/place")
        assert resp.status_code == 400
        assert "Provide either" in resp.json()["detail"]

    def test_both_source_and_files_is_400(self, client):
        c, tmp_path = client
        src = tmp_path / "scph1001.bin"
        src.write_bytes(b"x")
        resp = c.post(
            "/api/v1/bios/ps1-bios/place",
            data={"source_path": str(src)},
            files={"files": ("scph1001.bin", b"x", "application/octet-stream")},
        )
        assert resp.status_code == 400
        assert "not both" in resp.json()["detail"]

    def test_successful_placement_via_source_path_updates_presence(self, client):
        c, tmp_path = client
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "scph1001.bin").write_bytes(b"bios-bytes")

        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(src_dir)})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["slug"] == "ps1-bios"
        assert body["is_present"] is True
        assert body["copied"] == ["scph1001.bin"]
        assert (tmp_path / "test-bios" / "scph1001.bin").read_bytes() == b"bios-bytes"

    def test_successful_placement_via_file_upload(self, client):
        c, tmp_path = client
        resp = c.post(
            "/api/v1/bios/ps1-bios/place",
            files={"files": ("scph1001.bin", b"uploaded-bytes", "application/octet-stream")},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["copied"] == ["scph1001.bin"]
        assert (tmp_path / "test-bios" / "scph1001.bin").read_bytes() == b"uploaded-bytes"

    def test_rejected_placement_is_400_with_message(self, client):
        c, tmp_path = client
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "readme.txt").write_text("not a bios")

        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(src_dir)})

        assert resp.status_code == 400
        assert "No PS1 BIOS" in resp.json()["detail"]

    def test_nonexistent_source_path_is_400(self, client):
        c, tmp_path = client
        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(tmp_path / "missing")})
        assert resp.status_code == 400

    def test_app_owned_source_path_is_422(self, client, protected_target):  # noqa: F811
        c, tmp_path = client

        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": protected_target})

        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": "This path cannot be used."}
        assert not (tmp_path / "test-bios").exists()

    def test_source_folder_holding_the_app_is_422(self, client, app_root):  # noqa: F811
        c, tmp_path = client

        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(app_root)})

        assert resp.status_code == 422, resp.text
        assert not (tmp_path / "test-bios").exists()

    def test_link_to_an_app_file_inside_the_source_folder_is_422(self, client, app_root):  # noqa: F811
        c, tmp_path = client
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        _symlink_or_skip(src_dir / "scph1001.bin", app_root / ".env")

        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(src_dir)})

        assert resp.status_code == 422, resp.text
        assert not (tmp_path / "test-bios" / "scph1001.bin").exists()

    def test_requires_admin_permission(self, client):
        c, tmp_path = client
        from backend.core.dependencies import get_active_user

        c.app.dependency_overrides[get_active_user] = _non_admin_user
        src = tmp_path / "scph1001.bin"
        src.write_bytes(b"x")
        resp = c.post("/api/v1/bios/ps1-bios/place", data={"source_path": str(src)})
        assert resp.status_code == 403


class TestListRouteIncludesRequiredField:
    def test_get_bios_includes_required_flag(self, client):
        c, _ = client
        resp = c.get("/api/v1/bios")
        assert resp.status_code == 200
        body = resp.json()
        assert body["items"][0]["slug"] == "ps1-bios"
        assert body["items"][0]["required"] is True


class TestListRoutePagination:
    """GET /api/v1/bios returns Page[BiosItem]."""

    def _entries(self, n):
        return [
            {
                "slug": f"bios-{i}",
                "name": f"BIOS {i}",
                "bios_group": "ps1",
                "bios_path": f"test-bios-{i}",
                "required": True,
            }
            for i in range(n)
        ]

    def test_envelope_shape_and_first_page(self, client, monkeypatch):
        c, _ = client
        from backend.api.routes import bios as bios_mod

        monkeypatch.setattr(bios_mod, "load_bios_requirements", lambda: self._entries(3))

        resp = c.get("/api/v1/bios", params={"limit": 2, "offset": 0})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 3
        assert body["limit"] == 2
        assert body["offset"] == 0
        assert [item["slug"] for item in body["items"]] == ["bios-0", "bios-1"]

    def test_offset_returns_remaining_page(self, client, monkeypatch):
        c, _ = client
        from backend.api.routes import bios as bios_mod

        monkeypatch.setattr(bios_mod, "load_bios_requirements", lambda: self._entries(3))

        resp = c.get("/api/v1/bios", params={"limit": 2, "offset": 2})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 3
        assert [item["slug"] for item in body["items"]] == ["bios-2"]

    def test_default_pagination_returns_all_when_under_default_limit(self, client):
        c, _ = client
        resp = c.get("/api/v1/bios")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["limit"] == 50
        assert body["offset"] == 0
        assert body["total"] == 1
