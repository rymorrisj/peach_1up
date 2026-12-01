"""VM provisioning for Peach 1UP.

Creates 86Box configs for Win95/Win98/WinXP environments on first launch or
environment creation. 86Box VM files are placed under emulators/86box/vms/{slug}/.
All output paths are resolved and validated before use. Subprocess args are
constructed from validated, computed values only, no user input reaches a
subprocess call directly.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from fastapi import HTTPException

from backend.core.logger import get_logger
from backend.core.settings import get_base_path
from backend.models.environment import EnvironmentItem
from backend.service.utils.emulator_catalog import get_86box_profile
from backend.constants import BOX86_DISK_SUFFIXES, BOX86_PLATFORMS, DOSBOX_PLATFORMS
from backend.service.utils.platforms_config import get_platforms_config
from backend.service.utils.ini_writer import patch_ini
from backend.service.utils.emulator_catalog import get_86box_rom_path, get_install_path
from backend.service.utils.path_utils import resolve_under
from backend.service.utils.slug_generator import PLAIN_SLUG_PATTERN
from backend.service.utils.vm.vhd import _build_vhd_footer

logger = get_logger(__name__)


def _load_default_disk_size_mb(platform: str) -> int:
    """Load default_disk_size_mb for *platform* from platforms.yaml."""
    platforms_yaml = get_base_path() / "config" / "platforms.yaml"
    try:
        platforms_config = get_platforms_config()
    except FileNotFoundError:
        raise FileNotFoundError(f"platforms.yaml not found at {platforms_yaml}")
    if not isinstance(platforms_config, dict) or platform not in platforms_config:
        raise FileNotFoundError(f"Platform '{platform}' not found in platforms.yaml, cannot determine disk size.")
    size = platforms_config[platform].get("default_disk_size_mb")
    if size is None:
        raise FileNotFoundError(f"default_disk_size_mb not defined for platform '{platform}' in platforms.yaml.")
    return int(size)


def box86_config_path(platform: str, working_image_path: str | None) -> str | None:
    """The only valid config_path: beside the image, because 86Box stores the disk as a bare filename."""
    if platform not in BOX86_PLATFORMS or not working_image_path:
        return None
    return str(Path(working_image_path).parent / "86box.cfg")


def _vm_name(environment: EnvironmentItem) -> str:
    return environment.slug or f"p{environment.id}"


def require_disk_suffix(path: Path) -> None:
    """422 for a disk image 86Box cannot launch. A format is never renamed."""
    if path.suffix.lower() not in BOX86_DISK_SUFFIXES:
        accepted = ", ".join(BOX86_DISK_SUFFIXES)
        raise HTTPException(422, detail=f"Unsupported disk image extension '{path.suffix}'. Accepted: {accepted}.")


def dos_image_path(name: str) -> Path:
    """Where the app creates a DOS image, derived on the server from a plain slug."""
    if not re.fullmatch(PLAIN_SLUG_PATTERN, name):
        raise ValueError(f"Environment slug '{name}' cannot name a DOS image.")
    return resolve_under(get_base_path() / "library" / "system" / "os" / "dos", f"{name}.img")


def has_provisioned_disk(platform: str, name: str) -> bool:
    """True when the place a new disk for *name* would go already holds one."""
    if platform in DOSBOX_PLATFORMS:
        return dos_image_path(name).exists()
    vm_dir = get_base_path() / "emulators" / "86box" / "vms" / name
    return any((vm_dir / f"disk{suffix}").exists() for suffix in BOX86_DISK_SUFFIXES)


def provision_86box_vm(
    environment: EnvironmentItem,
    box86_path: str,
    rom_path: str,
    hardware_profile: str = "standard",
) -> tuple[str | None, str, str]:
    """Create a raw fixed-size VHD and 86Box INI config for a Win95/Win98 environment."""
    platform = environment.platform
    if platform not in BOX86_PLATFORMS:
        raise ValueError(f"provision_86box_vm: unsupported platform '{platform}'")

    disk_size_mb = _load_default_disk_size_mb(platform)
    size_bytes = disk_size_mb * 1024 * 1024
    cylinders = size_bytes // (16 * 63 * 512)

    profile = get_86box_profile(hardware_profile)
    machine = getattr(environment, "machine_override", None) or profile["machine"]

    vms_base = (get_base_path() / "emulators" / "86box" / "vms").resolve()
    vm_name = _vm_name(environment)
    cfg_dir = resolve_under(vms_base, vm_name)
    if cfg_dir.parent != vms_base or cfg_dir != vms_base / vm_name:  # a stored slug may predate validation
        raise ValueError(f"Environment slug '{vm_name}' does not name its own folder inside emulators/86box/vms.")

    effective_iso_path = None
    if environment.base_image_path:
        from backend.service.utils.path_utils import normalise_path
        from backend.service.utils.disk_utils import has_valid_mbr

        base_img = normalise_path(environment.base_image_path)
        if not base_img.exists():
            raise FileNotFoundError(
                f"Base image not found: {base_img}. Ensure base_image_path is set to a valid image before provisioning."
            )
        try:
            is_pre_installed = base_img.suffix.lower() not in {".iso", ".cue"} and has_valid_mbr(base_img)
        except ValueError, OSError:
            is_pre_installed = False
    else:
        base_img = None
        is_pre_installed = False

    vhd_path = cfg_dir / ("disk" + (base_img.suffix.lower() if is_pre_installed else ".vhd"))
    require_disk_suffix(vhd_path)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if has_provisioned_disk(platform, vm_name):
        raise FileExistsError(f"A disk already exists in emulators/86box/vms/{vm_name}, it will not be overwritten.")
    cfg_path = Path(box86_config_path(platform, str(vhd_path)))
    vhd_path.touch(exist_ok=False)  # claims the name, so a concurrent run cannot write over it
    try:
        if is_pre_installed:
            required = base_img.stat().st_size
            usage = shutil.disk_usage(cfg_dir)
            if usage.free < required:
                raise OSError(
                    f"Insufficient disk space to copy pre-installed image: "
                    f"need {required // (1024 * 1024)} MiB, "
                    f"only {usage.free // (1024 * 1024)} MiB free in {cfg_dir}."
                )
            try:
                shutil.copy2(str(base_img), str(vhd_path))
            except OSError as exc:
                raise OSError(f"Failed to copy pre-installed image '{base_img}' to VM directory: {exc}") from exc
        else:
            usage = shutil.disk_usage(cfg_dir)
            if usage.free < size_bytes:
                raise OSError(
                    f"Insufficient disk space to create VHD: "
                    f"need {size_bytes // (1024 * 1024)} MiB, "
                    f"only {usage.free // (1024 * 1024)} MiB free in {cfg_dir}."
                )
            footer = _build_vhd_footer(size_bytes)
            with vhd_path.open("r+b") as f:
                f.seek(size_bytes - 512 - 1)
                f.write(b"\x00")
                f.write(footer)
            if base_img is not None and base_img.suffix.lower() in {".iso", ".cue"}:
                effective_iso_path = base_img

        edits: dict[str, dict[str, str]] = {
            "General": {"boot_order": "cdrom_fdd_hdd"},
            "Machine": {
                "machine": machine,
                "cpu_family": profile["cpu_family"],
                "cpu_speed": str(profile["cpu_speed"]),
                "cpu_multi": str(profile["cpu_multi"]),
                "mem_size": str(profile["mem_size"]),
                "cpu_use_dynarec": str(profile["cpu_use_dynarec"]),
                "fpu_type": profile["fpu_type"],
            },
            "Video": {
                "gfxcard": profile["gfxcard"],
                "vid_renderer": profile["vid_renderer"],
            },
            "Sound": {"sndcard": profile["sndcard"]},
            "Keyboard": {"keyboard_type": profile["keyboard_type"]},
            "Mouse": {"mouse_type": profile["mouse_type"]},
            "Hard disks": {
                "hdd_01_fn": vhd_path.name,
                "hdd_01_ide_channel": "0:0",
                "hdd_01_parameters": f"63, 16, {cylinders}, 0, ide",
                "hdd_01_speed": "ramdisk",
            },
            "Paths": {"rompath": str(Path(rom_path)).replace("\\", "/")},
            "Network": {"net_01_link": "0"},
        }

        if profile.get("slug") == "midi":
            edits["MIDI"] = {"midi_device": "nuked_sc55"}

        if effective_iso_path is not None:
            iso_fwd = effective_iso_path.resolve().as_posix()
            edits["Floppy and CD-ROM drives"] = {
                "cdrom_02_image_path": iso_fwd,
                "cdrom_02_parameters": "1, atapi",
                "cdrom_02_ide_channel": "0:1",
            }

        patch_ini(cfg_path, edits)  # atomic and last, so a failed call never leaves a config behind
    except BaseException:
        try:
            vhd_path.chmod(0o600)  # copy2 carries a read only flag over, which blocks unlink on Windows
            vhd_path.unlink()
        except OSError as exc:
            logger.error("Could not remove disk %s after failed provisioning: %s", vhd_path, exc)
        raise

    return str(effective_iso_path) if effective_iso_path else None, str(vhd_path), str(cfg_path)


def provision_dosbox_drive(
    environment: EnvironmentItem,
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Create the FAT16 C: image for a DOS environment at its derived path.

    DOSBox-X needs no machine config file, so config_path stays null. A stored
    working_image_path is ignored and an existing file is never overwritten.

    Returns the (base, working, config, install, rom) tuple shared with the
    86Box path; only ``working`` is populated. Raises on any failure.
    """
    platform = environment.platform
    if platform not in DOSBOX_PLATFORMS:
        raise ValueError(f"provision_dosbox_drive: unsupported platform '{platform}'")

    from backend.service.utils.fat import format_fat16

    target = dos_image_path(_vm_name(environment))
    if target.exists():
        raise FileExistsError(f"A disk already exists at os/dos/{target.name}, it will not be overwritten.")

    size_mb = _load_default_disk_size_mb(platform)
    target.parent.mkdir(parents=True, exist_ok=True)

    required_bytes = size_mb * 1024 * 1024
    usage = shutil.disk_usage(target.parent)
    if usage.free < required_bytes:
        raise OSError(
            f"Insufficient disk space to create DOS drive image: "
            f"need {required_bytes // (1024 * 1024)} MiB, "
            f"only {usage.free // (1024 * 1024)} MiB free in {target.parent}."
        )

    try:
        format_fat16(target, size_mb)  # opens the file exclusively
    except OSError as exc:
        if not isinstance(exc, FileExistsError):  # any other failure is on a file this call made
            target.unlink(missing_ok=True)
        raise
    logger.info("Provisioned DOS drive image %s (%d MB)", target, size_mb)
    return None, str(target), None, None, None


def provision_environment(
    environment: EnvironmentItem,
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Provision a working image for an environment, selecting the backend by platform.

    Returns (base_image_path, working_image_path, config_path, install_path,
    rom_path) but never persists them, the caller owns the write, since it
    owns the db session. install_path and rom_path are the 86Box binary and
    ROM directory already resolved during provisioning, returned so a launch
    that immediately follows can reuse them instead of re-resolving from scratch.
    """
    platform = environment.platform

    if platform in DOSBOX_PLATFORMS:
        return provision_dosbox_drive(environment)

    if platform in BOX86_PLATFORMS:
        _box86_install = get_install_path("86box")
        box86_path = str(_box86_install) if _box86_install and _box86_install.is_file() else ""
        if not box86_path:
            raise RuntimeError(
                "86Box executable not found, cannot provision 86Box config. Install it via the Emulators page."
            )
        rom_dir = get_86box_rom_path(Path(box86_path))
        hw_profile = getattr(environment, "hardware_profile", None) or "standard"
        iso_path, img_path, cfg_path = provision_86box_vm(environment, box86_path, str(rom_dir), hw_profile)
        return iso_path, img_path, cfg_path, box86_path, str(rom_dir)

    return None, None, None, None, None
