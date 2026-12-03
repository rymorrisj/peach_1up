"""The media grant: one secure file entry for single-file formats, a guarded recursive folder
grant for sibling-file formats and disc folders, and no inherit entry anywhere.

Config building only: no wincage launch, process or AppContainer call is made.
"""

import tomllib
from pathlib import Path

import pytest

from backend.service.utils.emulator_catalog import SandboxConfigUnavailable, media_broker_files
from backend.tests.test_normalise_path import app_root  # noqa: F401, shared fixture

_DESCRIPTORS = Path(__file__).resolve().parents[2] / "config" / "emulators"


def _entries(media: Path) -> list[tuple[str, str, str]]:
    return [(b.path, b.access, b.mode) for b in media_broker_files(media)]


@pytest.mark.parametrize("name", ["game.iso", "game.bin", "game.chd", "game.cdi", "game.pkg"])
def test_single_file_media_gets_only_a_secure_file_entry(tmp_path, name):
    media = tmp_path / "games" / name

    assert _entries(media) == [(str(media), "r", "secure")]


@pytest.mark.parametrize("name", ["game.cue", "game.gdi", "default.xex"])
def test_sibling_file_media_gets_the_recursive_folder_grant(tmp_path, name):
    folder = tmp_path / "games"
    folder.mkdir()

    assert _entries(folder / name) == [(str(folder.resolve()), "r", "grant")]


def test_disc_folder_gets_the_recursive_grant_on_the_folder_itself(tmp_path):
    disc = tmp_path / "games" / "BLUS30001"
    disc.mkdir(parents=True)

    assert _entries(disc) == [(str(disc.resolve()), "r", "grant")]


def test_sibling_media_in_the_app_base_folder_is_rejected(app_root):  # noqa: F811
    with pytest.raises(SandboxConfigUnavailable) as excinfo:
        media_broker_files(app_root / "game.cue")

    message = str(excinfo.value)
    assert "library/" in message and "subfolder" in message and "drive root" in message


def test_disc_folder_holding_app_files_is_rejected(app_root):  # noqa: F811
    with pytest.raises(SandboxConfigUnavailable):
        media_broker_files(app_root)


def test_single_file_in_the_app_base_folder_needs_no_folder_grant(app_root):  # noqa: F811
    media = app_root / "game.iso"

    assert _entries(media) == [(str(media), "r", "secure")]


def test_drive_root_parent_is_rejected(tmp_path, monkeypatch):
    # Isolate the drive-root rule from the protected-location rule, which already refuses a root
    # on the app's own drive.
    from backend.service.utils import path_utils

    monkeypatch.setattr(path_utils, "reject_protected_path", lambda *a, **k: None)

    with pytest.raises(SandboxConfigUnavailable):
        media_broker_files(Path(tmp_path.anchor) / "game.cue")


def test_no_descriptor_declares_an_inherit_entry():
    declared = {
        path.stem: [
            e
            for e in tomllib.loads(path.read_text(encoding="utf-8")).get("container_broker_files", [])
            if e.get("mode") == "inherit"
        ]
        for path in _DESCRIPTORS.glob("*.toml")
    }

    assert {slug: entries for slug, entries in declared.items() if entries} == {}


@pytest.mark.parametrize("name", ["game.iso", "game.cue", "game.gdi", "default.xex"])
def test_no_media_grant_is_an_inherit_entry(tmp_path, name):
    (tmp_path / "games").mkdir()

    assert all(mode != "inherit" for _, _, mode in _entries(tmp_path / "games" / name))
