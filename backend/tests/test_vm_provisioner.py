"""Unit tests for backend/service/utils/vm/provisioner.py.

Covers _load_default_disk_size_mb against the real platforms.yaml (the pattern
test_sandbox.py uses for _load_platform_limits), provision_86box_vm's path
structure with the image write stubbed out, its VM folder and no-overwrite
guards, and provision_dosbox_drive's preconditions.
"""

from pathlib import Path
import types

import pytest


# ---------------------------------------------------------------------------
# _load_default_disk_size_mb
# ---------------------------------------------------------------------------


class TestLoadDefaultDiskSizeMb:
    def test_known_platform_returns_real_default_from_platforms_yaml(self):
        """Unpatched, against the shipped config/platforms.yaml."""
        from backend.service.utils.vm.provisioner import _load_default_disk_size_mb

        assert _load_default_disk_size_mb("win95") == 1024

    def test_unknown_platform_raises_file_not_found_naming_the_platform(self):
        from backend.service.utils.vm.provisioner import _load_default_disk_size_mb

        with pytest.raises(FileNotFoundError, match="nonexistent_platform_xyz"):
            _load_default_disk_size_mb("nonexistent_platform_xyz")


# ---------------------------------------------------------------------------
# provision_86box_vm, path structure (image bytes stubbed)
# ---------------------------------------------------------------------------

_FAKE_PROFILE = {
    "slug": "standard",
    "machine": "bf6",
    "cpu_family": "pentium2_deschutes",
    "cpu_speed": 300000000,
    "cpu_multi": 3.5,
    "cpu_use_dynarec": 1,
    "fpu_type": "internal",
    "mem_size": 131072,
    "gfxcard": "px_trio64vplus_pci",
    "vid_renderer": "qt_software",
    "sndcard": "sb16_pnp",
    "keyboard_type": "keyboard_ps2",
    "mouse_type": "ps2",
}


@pytest.fixture
def footer_calls(tmp_path, monkeypatch):
    """Root the provisioner at tmp_path and stub the image write two ways so
    nothing large lands on disk: _build_vhd_footer returns fixed bytes, and the
    disk size is patched to 1 MB so the inline seek/write stays tiny. Returns the
    sizes the footer was built for."""
    import backend.service.utils.vm.provisioner as provisioner_mod

    monkeypatch.setattr(provisioner_mod, "get_base_path", lambda: tmp_path)
    monkeypatch.setattr(provisioner_mod, "get_86box_profile", lambda _: _FAKE_PROFILE)
    monkeypatch.setattr(provisioner_mod, "_load_default_disk_size_mb", lambda platform: 1)

    calls = []

    def _fake_build_vhd_footer(size_bytes):
        calls.append(size_bytes)
        return b"\x00" * 512

    monkeypatch.setattr(provisioner_mod, "_build_vhd_footer", _fake_build_vhd_footer)
    return calls


def _provision(tmp_path, *, slug="my-test-env", base_image_path=None):
    from backend.service.utils.vm.provisioner import provision_86box_vm

    environment = types.SimpleNamespace(
        platform="win95",
        slug=slug,
        id=42,
        base_image_path=base_image_path,
        machine_override=None,
    )
    return provision_86box_vm(
        environment,
        box86_path="unused",
        rom_path=str(tmp_path / "roms"),
        hardware_profile="standard",
    )


def _pre_installed_image(path: Path) -> str:
    """A file with an MBR signature, which provisioning copies as an installed disk."""
    path.write_bytes(b"\x00" * 510 + b"\x55\xaa")
    return str(path)


class TestProvision86BoxVmPathStructure:
    """Only the 86Box path has a fixed layout to assert on
    (emulators/86box/vms/<slug>/); provision_dosbox_drive writes to a
    caller-supplied working_image_path.
    """

    def test_image_and_config_land_under_vms_slug_dir_not_cwd(self, tmp_path, footer_calls):
        iso_path, vhd_path_str, cfg_path_str = _provision(tmp_path)

        expected_vm_dir = (tmp_path / "emulators" / "86box" / "vms" / "my-test-env").resolve()
        vhd_path = Path(vhd_path_str)
        cfg_path = Path(cfg_path_str)

        assert iso_path is None
        assert vhd_path.parent == expected_vm_dir
        assert cfg_path.parent == expected_vm_dir
        assert vhd_path.name == "disk.vhd"
        assert cfg_path.name == "86box.cfg"
        assert vhd_path.exists()
        assert cfg_path.exists()
        assert footer_calls == [1 * 1024 * 1024]

        cwd = Path.cwd().resolve()
        assert cwd not in vhd_path.parents
        assert cwd not in cfg_path.parents

    def test_unsupported_platform_raises_before_any_directory_is_created(self, tmp_path, monkeypatch):
        import backend.service.utils.vm.provisioner as provisioner_mod

        monkeypatch.setattr(provisioner_mod, "get_base_path", lambda: tmp_path)
        environment = types.SimpleNamespace(platform="ps2", slug="my-test-env", id=42)

        with pytest.raises(ValueError, match="unsupported platform 'ps2'"):
            provisioner_mod.provision_86box_vm(
                environment,
                box86_path="unused",
                rom_path=str(tmp_path / "roms"),
            )

        assert not (tmp_path / "emulators").exists()


class TestProvision86BoxVmGuards:
    @pytest.mark.parametrize("slug", ["x/../other-slug", "..", ".", "nested/folder", "/outside"])
    def test_a_stored_slug_cannot_reach_another_folder(self, tmp_path, footer_calls, slug):
        vms = tmp_path / "emulators" / "86box" / "vms"
        other = vms / "other-slug"
        other.mkdir(parents=True)
        (other / "disk.vhd").write_bytes(b"installed system")

        with pytest.raises(ValueError):
            _provision(tmp_path, slug=slug)

        assert (other / "disk.vhd").read_bytes() == b"installed system"
        assert list(other.iterdir()) == [other / "disk.vhd"]
        assert list(vms.iterdir()) == [other]
        assert footer_calls == []

    @pytest.mark.parametrize(
        "existing,base_name",
        [("disk.vhd", None), ("disk.vhd", "installed.img"), ("disk.img", "installed.img")],
    )
    def test_an_existing_disk_is_never_overwritten(self, tmp_path, footer_calls, existing, base_name):
        cfg_dir = tmp_path / "emulators" / "86box" / "vms" / "my-test-env"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / existing).write_bytes(b"installed system")
        base = _pre_installed_image(tmp_path / base_name) if base_name else None

        with pytest.raises(FileExistsError, match="will not be overwritten"):
            _provision(tmp_path, base_image_path=base)

        assert (cfg_dir / existing).read_bytes() == b"installed system"
        assert list(cfg_dir.iterdir()) == [cfg_dir / existing]
        assert footer_calls == []

    @pytest.mark.parametrize("base_name", [None, "installed.img"])
    def test_a_failure_removes_only_what_the_call_created(self, tmp_path, footer_calls, monkeypatch, base_name):
        import backend.service.utils.vm.provisioner as provisioner_mod

        cfg_dir = tmp_path / "emulators" / "86box" / "vms" / "my-test-env"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "86box.cfg").write_bytes(b"[General]\n")
        base = _pre_installed_image(tmp_path / base_name) if base_name else None
        if base:
            Path(base).chmod(0o444)  # the copy inherits read only and must still be removable

        def _fail(*args, **kwargs):
            raise OSError("config write failed")

        with monkeypatch.context() as patched:
            patched.setattr(provisioner_mod, "patch_ini", _fail)
            with pytest.raises(OSError, match="config write failed"):
                _provision(tmp_path, base_image_path=base)

        assert list(cfg_dir.iterdir()) == [cfg_dir / "86box.cfg"]
        assert (cfg_dir / "86box.cfg").read_bytes() == b"[General]\n"
        if base:
            assert Path(base).is_file()

    def test_a_pre_installed_image_is_copied_beside_its_config(self, tmp_path, footer_calls):
        base = _pre_installed_image(tmp_path / "installed.img")

        _, disk_path, cfg_path = _provision(tmp_path, base_image_path=base)

        assert Path(disk_path).name == "disk.img"
        assert Path(disk_path).read_bytes() == Path(base).read_bytes()
        assert Path(cfg_path) == Path(disk_path).parent / "86box.cfg"


# ---------------------------------------------------------------------------
# provision_dosbox_drive preconditions
# ---------------------------------------------------------------------------


class TestProvisionDosboxDrive:
    def test_existing_working_image_is_returned_without_reformatting(self, tmp_path, monkeypatch):
        """CLAUDE.md: never write to or overwrite an existing image. A second
        provision pass on an already-provisioned environment must be a no-op,
        not a reformat that discards the user's installed DOS software."""
        import backend.service.utils.vm.provisioner as provisioner_mod
        from backend.service.utils import fat as fat_mod

        existing = tmp_path / "drives" / "c.img"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"\xf8" * 1024)

        def _format_should_not_be_called(*a, **kw):
            raise AssertionError("format_fat16 must not touch an existing image")

        monkeypatch.setattr(fat_mod, "format_fat16", _format_should_not_be_called)

        environment = types.SimpleNamespace(
            platform="dos",
            slug="my-dos-env",
            id=1,
            working_image_path=str(existing),
        )

        result = provisioner_mod.provision_dosbox_drive(environment)

        assert result == (None, str(existing.resolve()), None, None, None)
        assert existing.read_bytes() == b"\xf8" * 1024

    def test_missing_working_image_path_raises(self, tmp_path):
        """The path is preset when the environment row is seeded, so an unset
        one means seeding is broken; fail loudly rather than inventing a path."""
        import backend.service.utils.vm.provisioner as provisioner_mod

        environment = types.SimpleNamespace(
            platform="dos",
            slug="my-dos-env",
            id=1,
            working_image_path=None,
        )

        with pytest.raises(RuntimeError, match="no.*working_image_path"):
            provisioner_mod.provision_dosbox_drive(environment)

    def test_unsupported_platform_raises(self, tmp_path):
        import backend.service.utils.vm.provisioner as provisioner_mod

        environment = types.SimpleNamespace(
            platform="win95",
            slug="my-env",
            id=1,
            working_image_path=str(tmp_path / "c.img"),
        )

        with pytest.raises(ValueError, match="unsupported platform 'win95'"):
            provisioner_mod.provision_dosbox_drive(environment)


# INTEGRATION TEST NEEDED: the VHD write itself is stubbed above
# (_build_vhd_footer plus a 1 MB size), so nothing verifies that a
# full-size image with a real footer is one 86Box actually mounts, or that
# the insufficient-disk-space guards fire against a real volume.
