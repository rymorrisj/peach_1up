"""
Derived emulator path resolution.

OS-neutral leaf module: it depends only on ``backend.core.settings``
(itself a leaf importing nothing from ``backend``), so it can be imported from
anywhere in the codebase without risking an import cycle.

It exists to break one: ``emulator_descriptor.py`` needs the derived-path map to
check broker-file path identity, but the map used to live in
``host_os/windows/app_container.py``, which imports ``emulator_catalog.py``,
which imports ``emulator_descriptor.py``. Holding the map here lets
``emulator_descriptor`` import it directly at module level, while
``app_container._resolve_path_key`` keeps its settings tier and its
``SandboxError`` raising and delegates only the map lookup here.
"""

from __future__ import annotations

from pathlib import Path

from backend.core.settings import get_base_path


def resolve_derived_path(path_key: str, slug: str) -> str | None:
    """Resolve *path_key* to an absolute path derived from the base path.

    Covers the descriptive-name keys used by ``container_broker_files`` in
    ``config/emulators/<slug>.toml``. Keys resolved from the settings system are
    deliberately not handled here; they stay with the caller that owns that tier.

    Args:
        path_key: Value from ``container_broker_files[].path_key``.
        slug: Emulator slug; used to derive slug-specific sub-paths.

    Returns:
        The resolved absolute path as a string, or ``None`` if *path_key* is not
        a derived key. ``None`` means "not mine", not "invalid": the caller
        decides whether an unresolved key is an error.
    """
    base = get_base_path()
    derived: dict[str, Path] = {
        # Folder holding every emulator install dir. Granted "rx" + "secure"
        # (this folder only) so a container can traverse and list its parent.
        "emulators_root": base / "emulators",
        # Emulator install root (binary directory).
        "install_dir": base / "emulators" / slug,
        # Emulator config directory (same as install root for portable layout).
        "config_dir": base / "emulators" / slug,
        # xemu NVRAM/VM state directory.
        "nvram": base / "emulators" / slug / "vms",
        # xemu HDD image fallback: grants the whole xemu emulator dir when launch_paths
        # does not supply the specific .qcow2 path.
        "hdd_image": base / "emulators" / "xemu",
    }

    if path_key in derived:
        return str(derived[path_key])
    return None
