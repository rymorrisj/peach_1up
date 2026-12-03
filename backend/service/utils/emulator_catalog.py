import logging
import tomllib
from pathlib import Path
from typing import Dict, Any, TYPE_CHECKING, get_args

from pydantic import ValidationError

from backend.constants_generated import InstallType
from backend.core.settings import get_base_path
from backend.service.utils import settings as _settings
from backend.service.utils.emulator_descriptor import EmulatorDescriptor
from backend.service.utils.platforms_config import get_platforms_config as _load_platforms_config

if TYPE_CHECKING:
    from wincage import SandboxConfig

_logger = logging.getLogger(__name__)

_EMULATORS_DIR = get_base_path() / "config" / "emulators"
_BASE_DIR = get_base_path() / "emulators"
_PROFILES_PATH = get_base_path() / "library" / "system" / "templates" / "86box" / "86box-profiles.toml"
_PROFILES_DIR = get_base_path() / "library" / "system" / "templates" / "86box"

_catalog_cache: dict | None = None

# The generated InstallType Literal is the single source of truth for the
# allowed install_type vocabulary. TOMLs are hand-authored and unschema'd, so
# a typo'd install_type is validated at parse time, the producer choke-point,
# rather than surfacing later as an inconsistently-hit dispatch failure.
_VALID_INSTALL_TYPES: frozenset[str] = frozenset(get_args(InstallType))


def _load_raw_catalog() -> dict:
    global _catalog_cache
    if _catalog_cache is None:
        emulators = []
        bios_requirements = []
        for path in sorted(_EMULATORS_DIR.glob("*.toml")):
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            install_type = raw.get("install_type", "zip")
            try:
                if install_type not in _VALID_INSTALL_TYPES:
                    raise ValueError(
                        f"{path.name} has install_type '{install_type}', which is not "
                        f"a valid InstallType {sorted(_VALID_INSTALL_TYPES)}. Fix the "
                        "TOML or add the value to config/constants.yaml install_types "
                        "and regenerate constants."
                    )
                descriptor = EmulatorDescriptor.model_validate(raw)
            except (ValidationError, ValueError) as exc:
                _logger.error("Skipping invalid emulator descriptor %s: %s", path.name, exc)
                continue
            # model_dump(exclude_none=True) keeps every existing consumer's
            # bare-dict .get()/[...] contract intact: unset Optional fields
            # stay absent from the dict (as they were pre-Pydantic) rather
            # than appearing with an explicit None value, which would flip
            # "key" in entry checks (e.g. get_settings_key) from False to True.
            entry = descriptor.model_dump(exclude_none=True)
            emulators.append(entry)
            for dep in entry.get("dependencies", []):
                bios_path = dep.get("bios_path", "")
                if not bios_path:
                    continue
                bios_requirements.append(
                    {
                        "slug": dep["name"],
                        "name": dep.get("display_name", dep["name"]),
                        "bios_group": dep.get("bios_group", ""),
                        "bios_path": bios_path,
                        "guidance_text": dep.get("guidance_text", ""),
                        "guidance_url": dep.get("guidance_url", ""),
                        "required": dep.get("required", True),
                        "required_files": dep.get("required_files"),
                        "required_glob": dep.get("required_glob"),
                        "required_glob_excludes": dep.get("required_glob_excludes"),
                    }
                )
        _catalog_cache = {
            "emulators": emulators,
            "bios_requirements": bios_requirements,
        }
    return _catalog_cache


def _get_platforms_config() -> Dict[str, Any]:
    """Return the parsed platforms.yaml config, delegates to platforms_config.get_platforms_config()."""
    return _load_platforms_config()


def get_settings_key(slug: str) -> str:
    """Return the settings key for a given emulator slug.

    Reads the ``settings_key`` field from config/emulators/<slug>.toml if present;
    otherwise derives it as ``slug.upper().replace("-", "") + "_PATH"``.
    Falls back to the derived key for slugs not present in the catalog
    (e.g. emulators managed outside the TOML registry).
    """
    try:
        entry = get_emulator(slug)
        if "settings_key" in entry:
            return entry["settings_key"]
    except ValueError:
        pass
    return slug.upper().replace("-", "") + "_PATH"


def get_backend_for_platform(platform: str) -> str:
    """Return the backend slug for a given platform from platforms.yaml.

    Reads the ``backend`` field from the platform's config block.

    Raises:
        ValueError: If the platform is not in platforms.yaml or has no ``backend`` key.
    """
    config = _get_platforms_config()
    platform_config = config.get(platform)
    if not platform_config or not isinstance(platform_config, dict):
        raise ValueError(f"Platform '{platform}' not found in platforms.yaml")
    backend = platform_config.get("backend")
    if not backend:
        raise ValueError(f"Platform '{platform}' has no 'backend' key in platforms.yaml")
    return str(backend)


def get_86box_profile(slug: str) -> dict:
    """Return the 86Box hardware profile dict for *slug*.

    Reads from library/system/templates/86box/86box-profiles.toml if present;
    falls back to reading individual files from library/system/templates/86box/
    for development use.

    Raises:
        ValueError: If the slug is not found in any profile file.
        FileNotFoundError: If neither the merged TOML nor the source directory exists.
    """
    if _PROFILES_PATH.exists():
        data = tomllib.loads(_PROFILES_PATH.read_text(encoding="utf-8"))
        profiles = data.get("profiles", [])
    elif _PROFILES_DIR.is_dir():
        profiles = [tomllib.loads(f.read_text(encoding="utf-8")) for f in sorted(_PROFILES_DIR.glob("*.toml"))]
    else:
        raise FileNotFoundError(
            f"86Box profiles not found, expected {_PROFILES_PATH} or {_PROFILES_DIR}. "
            "Ensure library/system/templates/86box/ exists and contains .toml profile files."
        )
    for profile in profiles:
        if profile.get("slug") == slug:
            return profile
    raise ValueError(
        f"Unknown 86Box hardware profile: {slug!r}. Available profiles are defined in library/system/templates/86box/."
    )


def get_86box_rom_path(box86_binary: Path) -> Path:
    """Return the effective 86Box ROM directory for the given binary location.

    Sanctioned re-export of box86.resolve_rom_path, the one import site
    between the service layer and the box86 backend. Deferred import avoids
    a module-level cycle (box86 imports this module for catalog lookups).

    Raises:
        FileNotFoundError: If no ROM directory can be resolved.
    """
    from backend.service.backends.box86 import resolve_rom_path

    return resolve_rom_path(box86_binary)


def load_catalog() -> list[dict]:
    return _load_raw_catalog().get("emulators", [])


def get_emulator(slug: str) -> dict:
    for entry in load_catalog():
        if entry["slug"] == slug:
            return entry
    raise ValueError(f"Unknown emulator slug: {slug!r}")


def get_install_path(slug: str) -> Path | None:
    entry = get_emulator(slug)
    install_type = entry.get("install_type", "zip")
    binary = entry.get("binary", "")

    if install_type == "rom_pack":
        if binary:
            pack_dir = (get_base_path() / binary).resolve()
            try:
                if pack_dir.exists() and pack_dir.is_dir() and any(pack_dir.iterdir()):
                    return pack_dir
            except PermissionError:
                pass
        return None

    if binary:
        path = _BASE_DIR / slug / binary
        if path.exists():
            return path

    return None


def configure_emulator(slug: str) -> None:
    path = get_install_path(slug)
    if path is None:
        return

    exe_dir = path.parent

    if slug == "xemu":
        # xemu needs a fully-populated config, not just an empty sentinel file:
        # touching xemu.toml would produce invalid TOML and break xemu startup.
        # Reads through the same helper provision_xemu_defaults uses, so this
        # startup check and launch-time provisioning agree on which keys count
        # as set. Keys left unset here are defaulted from the resolved config
        # directory at launch; keys already set are preserved as-is.
        from backend.service.backends.xemu import (
            XEMU_ASSET_KEY_ORDER,
            read_xemu_asset_paths,
        )

        toml_path = exe_dir / "xemu.toml"
        unset = [k for k in XEMU_ASSET_KEY_ORDER if k not in read_xemu_asset_paths(toml_path)]
        if unset:
            _logger.info(
                "xemu global config at %s has no explicit value for %s. "
                "These will be provisioned from the resolved config directory "
                "(emulators/xemu/data/default/) at launch; set them explicitly via "
                "PATCH /api/v1/emulator-items/xemu/asset-paths to override.",
                toml_path,
                ", ".join(unset),
            )
    else:
        ensure_portable_mode(slug, path)
        if slug == "pcsx2":
            (exe_dir / "memcards").mkdir(exist_ok=True)


def detect_and_sync_all() -> None:
    for entry in load_catalog():
        slug = entry["slug"]
        if entry.get("install_type") == "rom_pack":
            continue
        if get_install_path(slug) is not None:
            try:
                configure_emulator(slug)
            except Exception as exc:
                _logger.warning("detect_and_sync_all: configure_emulator failed for %s: %s", slug, exc)


def get_emulator_sizing_platform(slug: str) -> str:
    """Return sizing_platform for a given emulator slug from config/emulators/<slug>.toml.

    It is used to look up CPU and memory limits in platforms.yaml. For
    emulators that span multiple platforms (e.g. 86box), the most-demanding platform
    is recorded so AppContainer limits are never under-resourced.

    Raises:
        ValueError: If the slug is not found or has no ``sizing_platform`` field.
    """
    entry = get_emulator(slug)
    sizing_platform = entry.get("sizing_platform")
    if not sizing_platform:
        raise ValueError(f"Emulator '{slug}' has no 'sizing_platform' field in config/emulators/{slug}.toml")
    return str(sizing_platform)


def _sandbox_setting(slug: str, field: str, default: bool) -> bool:
    """Read sandbox_{slug}_{field}. Anything but a real boolean reads as *default*, the descriptor value."""
    value = _settings.get(f"sandbox_{slug}_{field}", None)
    return value if isinstance(value, bool) else default


def _resolve_skip_flag(slug: str, field: str) -> bool:
    """Resolve a per-emulator Job Object skip flag, with the descriptor as the floor.

    *field* is ``skip_memory_limit`` or ``skip_cpu_limit``. Both are declared
    without a default on ``EmulatorDescriptor``, so a catalog hit always carries
    a real boolean; the ``.get(field, False)`` fallback only covers a slug that
    is not in the catalog at all.

    A descriptor value of ``False`` means the cap is deliberately enforced for
    this emulator, so a ``sandbox_{slug}_{field}`` settings row must not be able
    to waive it. This mirrors ``get_container_enabled``, where a TOML
    ``container_enabled = false`` likewise floors the settings override instead
    of being overridable by it. In both cases settings may only move the flag in
    the more-restrictive direction, never the less-restrictive one, so the
    descriptor stays the upper bound on what a settings row can switch off.
    """
    try:
        toml_val = bool(get_emulator(slug).get(field, False))
    except ValueError:
        return False

    override = _sandbox_setting(slug, field, toml_val)
    if override and not toml_val:
        _logger.debug(
            "Settings requested %s=True for '%s', but the descriptor enforces this "
            "limit (%s = false in config/emulators/%s.toml). Ignoring the override; "
            "the Job Object cap stays applied.",
            field,
            slug,
            field,
            slug,
        )
        return False

    return override


def get_skip_memory_limit(slug: str) -> bool:
    return _resolve_skip_flag(slug, "skip_memory_limit")


def get_skip_cpu_limit(slug: str) -> bool:
    return _resolve_skip_flag(slug, "skip_cpu_limit")


def get_container_enabled(slug: str) -> bool:
    try:
        toml_val = get_emulator(slug).get("container_enabled", False)
    except ValueError:
        return False
    if toml_val is False:
        return False
    return _sandbox_setting(slug, "container_enabled", bool(toml_val))


def get_container_config(slug: str, exe_path: str, user_item_id: int | None = None) -> "SandboxConfig":
    """Build the SandboxConfig for *slug*. The caller has already resolved the launch as sandboxed.

    Raises:
        SandboxError: stage=CONFIG_VALIDATION if any DACL path_key cannot be
            resolved.  Propagated directly from app_container.
    """
    from backend.service.utils.host_os.windows.app_container import (
        get_container_config as _build_config,
    )

    return _build_config(slug, exe_path, user_item_id=user_item_id)


def is_container_permanently_excluded(slug: str) -> bool:
    """Return True if *slug* can never run under AppContainer, for technical reasons.

    Distinct from ``container_enabled = false`` (currently disabled, may be
    enabled later once tested) and from ``container_hardcap_disabled`` (a
    display-only flag read by the frontend). This field is read only by
    ``resolve_container_enabled`` and must not be set for an emulator whose
    AppContainer status is merely "not yet enabled" rather than technically
    impossible, see DECISIONS.md 2026-06-04 for the xemu/QEMU TCG rationale,
    the only slug this currently applies to.
    """
    try:
        return bool(get_emulator(slug).get("container_permanently_excluded", False))
    except ValueError:
        return False


def resolve_container_enabled(slug: str, override: bool | None) -> bool:
    """Resolve the effective container_enabled flag for a launch.

    *override* is the per-profile/per-spec value (``Profile.container_enabled``
    / ``LaunchSpec.container_enabled``). ``None`` means no override was set, in
    which case the catalog/settings value from ``get_container_enabled(slug)``
    applies. A non-``None`` override normally wins, including over a TOML
    ``container_enabled = false`` default, this mirrors existing backend
    behavior and is not changed here.

    The one exception is a slug marked ``container_permanently_excluded``
    (see ``is_container_permanently_excluded``): the override is ignored
    unconditionally and this always returns False, regardless of what the
    profile or settings say. Job Object isolation is unaffected either way,
    only the AppContainer layer is unavailable, so a mismatched override is
    logged, not raised.
    """
    if is_container_permanently_excluded(slug):
        if override:
            _logger.warning(
                "Profile requested container_enabled=True for '%s', but AppContainer "
                "is permanently excluded for this emulator (see DECISIONS.md 2026-06-04). "
                "Ignoring the override; launching under Job Object isolation only.",
                slug,
            )
        return False
    return override if override is not None else get_container_enabled(slug)


class SandboxConfigUnavailable(RuntimeError):
    """A launch resolved as sandboxed has no buildable SandboxConfig. The coordinator refuses it with a 422."""


# Formats whose companion files (tracks, resources) sit beside them, so the folder must be readable.
_SIBLING_FORMATS = {".cue", ".gdi", ".xex"}


def media_broker_files(media: Path) -> list:
    """The one place a media grant is built. A single-file format gets a non-recursive read ACE on the
    file alone. A sibling-file format (above) or a disc folder gets a recursive read grant on its
    folder, refused unless that folder is neither a drive root nor holds the app's own files."""
    from backend.service.utils.path_utils import normalise_path
    from fastapi import HTTPException
    from wincage import BrokerFile

    if media.is_dir() or media.suffix.lower() in _SIBLING_FORMATS:
        folder = media if media.is_dir() else media.parent
        try:
            resolved = normalise_path(str(folder), tree=True)
            refused = resolved.parent == resolved
        except HTTPException, ValueError:
            refused = True
        if refused:
            raise SandboxConfigUnavailable(
                f"The sandbox cannot read '{folder}': this game needs its whole folder readable, and that "
                "folder is a drive root, holds Peach 1UP's own files (settings, database, logs), or is not "
                "an allowed path. Move the game into library/ or into its own subfolder and launch again."
            )
        return [BrokerFile(path=str(resolved), access="r", mode="grant")]
    return [BrokerFile(path=str(media), access="r", mode="secure")]


def build_media_broker_config(
    slug: str,
    exe_path: str,
    media_path: Path,
    user_item_id: int | None,
    container_enabled: bool,
) -> "SandboxConfig | None":
    """Build a SandboxConfig granting read-only broker access to *media_path* (see media_broker_files).

    Shared by backends whose only per-launch broker requirement is exposing
    the read-only media to the AppContainer
    (console.py, flycast.py, xenia.py, rpcs3.py for files). Backends with different broker-file needs
    (86box.py, xemu.py, dosbox.py) build their own SandboxConfig and do not
    use this helper. Returns None when container_enabled is false.
    """
    if not container_enabled:
        return None
    sandbox_config = get_container_config(slug, exe_path, user_item_id=user_item_id)
    sandbox_config.broker_files.extend(media_broker_files(media_path))
    return sandbox_config


def load_bios_requirements() -> list[dict]:
    return _load_raw_catalog().get("bios_requirements", [])


def _missing_required_files(
    dir_path: Path,
    required_files: list[str] | None,
    required_glob: str | None,
    required_glob_excludes: list[str] | None,
) -> list[str]:
    """Return descriptions of required files absent from dir_path.

    Falls back to non-empty-directory semantics when neither required_files
    nor required_glob is specified, most BIOS dependencies (DuckStation,
    PCSX2) auto-detect flexibly-named files by hash and have no fixed
    filename to check.
    """
    if not required_files and not required_glob:
        try:
            return [] if any(dir_path.iterdir()) else ["<directory is empty>"]
        except PermissionError:
            return ["<directory not readable>"]

    missing = [name for name in required_files or [] if not (dir_path / name).exists()]
    if required_glob:
        excludes = {name.lower() for name in (required_glob_excludes or [])}
        matches = [f for f in dir_path.glob(required_glob) if f.name.lower() not in excludes]
        if not matches:
            missing.append(f"a file matching '{required_glob}' (excluding {sorted(excludes)})")
    return missing


def check_bios_presence(
    bios_path: str,
    required_files: list[str] | None = None,
    required_glob: str | None = None,
    required_glob_excludes: list[str] | None = None,
) -> bool:
    path = (get_base_path() / bios_path).resolve()
    try:
        if not path.exists() or not path.is_dir():
            return False
        return not _missing_required_files(path, required_files, required_glob, required_glob_excludes)
    except PermissionError:
        return False


def ensure_portable_mode(slug: str, exe_path: "Path") -> None:
    """Create the portable sentinel file declared in the emulator descriptor.

    Reads portable_sentinel from the descriptor for slug. If the value is
    non-empty, touches the sentinel file next to the binary when it does not
    already exist. Idempotent, safe to call on every configure pass.
    """
    try:
        entry = get_emulator(slug)
    except ValueError:
        return
    sentinel = entry.get("portable_sentinel", "")
    if not sentinel:
        return
    sentinel_path = exe_path.parent / sentinel
    if not sentinel_path.exists():
        sentinel_path.touch()


def validate_bios_from_descriptor(slug: str) -> None:
    """Validate that BIOS directories declared in the emulator descriptor exist.

    Reads each [[dependencies]] entry that has a bios_path field, resolves it
    relative to the project root, and raises FileNotFoundError if the directory
    is absent or empty.

    Security: bios_path values come from project-internal TOMLs. Each resolved
    path is confirmed to remain within the project root.

    Raises:
        FileNotFoundError: If a required bios_path directory is missing or empty.
        ValueError: If a bios_path resolves outside the project root (config error).
    """
    try:
        entry = get_emulator(slug)
    except ValueError:
        return
    base = get_base_path().resolve()
    for dep in entry.get("dependencies", []):
        bios_path_str = dep.get("bios_path", "")
        if not bios_path_str:
            continue
        resolved = (base / bios_path_str).resolve()
        if not resolved.is_relative_to(base):
            raise ValueError(
                f"bios_path '{bios_path_str}' for slug '{slug}' resolves outside "
                "the project root, this indicates a corrupted descriptor."
            )
        display_name = dep.get("display_name", "BIOS")
        required = dep.get("required", True)
        if not resolved.exists() or not resolved.is_dir():
            if required:
                raise FileNotFoundError(
                    f"{display_name} directory not found: {resolved}. Place your BIOS files there before launching."
                )
            continue
        missing = _missing_required_files(
            resolved,
            dep.get("required_files"),
            dep.get("required_glob"),
            dep.get("required_glob_excludes"),
        )
        if missing and required:
            raise FileNotFoundError(
                f"{display_name} is missing required file(s) in {resolved}: {', '.join(missing)}. "
                "Place your BIOS files there before launching."
            )
