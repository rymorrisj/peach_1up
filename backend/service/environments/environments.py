from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models.environment import SLUG_MAX_LENGTH, EnvironmentItem, EnvironmentItemCreate, EnvironmentItemUpdate
from backend.service.media.file_access import PATH_REJECTED
from backend.service.utils.confirmation_tokens import consume as _consume
from backend.service.utils.path_utils import is_untrusted_remote_path, resolve_under, sanitize_relative_path
from backend.constants import BOX86_PLATFORMS, DOSBOX_PLATFORMS, PC_PLATFORMS
from backend.service.utils.platform_defaults import PROVISIONABLE_PLATFORMS
from backend.service.utils.slug_generator import slugify, unique_slug
from backend.service.utils.vm.provisioner import box86_config_path, has_provisioned_disk, require_disk_suffix


def _validate_image_path(path_str: str, *, must_exist: bool = True) -> Path:
    from backend.service.utils.path_utils import normalise_path

    try:
        # Checked twice: resolve() can expand a mapped drive or a link into UNC.
        resolved = normalise_path(str(normalise_path(path_str)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not must_exist:
        return resolved
    if not resolved.exists():
        raise HTTPException(status_code=400, detail="Path does not exist.")
    if not resolved.is_file():
        raise HTTPException(status_code=400, detail="Path is not a file.")
    return resolved


def _config_path(platform: str, image: str | None, submitted: str | None, stored: str | None = None) -> str | None:
    """The server derived config_path. A differing client value is refused on a text comparison alone."""
    derived = box86_config_path(platform, image)
    if submitted and (derived is None or Path(submitted) != Path(derived)):
        raise HTTPException(status_code=422, detail=PATH_REJECTED)
    if derived and derived != stored:
        _validate_image_path(derived, must_exist=False)
    return derived


def _probe_image_integrity(path: Path) -> bool:
    """Cheap interrupted-write/corruption check for a working image.

    Not a format validator (working images may be raw .img, .vhd, or a
    pre-installed copy with varying internal layouts), just confirms the
    file is non-empty and its header and tail (where a VHD footer would
    live, per vm/vhd.py) are actually readable. A zero-byte or truncated
    file from an interrupted copy fails this; a legitimately fresh,
    not-yet-installed disk image does not.
    """
    try:
        size = path.stat().st_size
        if size == 0:
            return False
        with path.open("rb") as f:
            if not f.read(512):
                return False
            f.seek(max(0, size - 512))
            if not f.read(512):
                return False
    except OSError:
        return False
    return True


def _environment_files_present(working: str | None, base: str | None, require_working: bool) -> bool:
    # A base image is optional. A configured one that is missing on disk fails.
    if base and not Path(base).is_file():
        return False
    return not require_working or bool(working) and _probe_image_integrity(Path(working))


def compute_environment_presence(environment: EnvironmentItem, *, require_working: bool = True) -> bool:
    """Uncached, boolean presence check for *environment*, safe to call on every
    read (list/detail/summary endpoints), nothing is persisted or cached, so
    this can never go stale the way the old persisted status column did.
    Same philosophy as check_bios_presence/validate_bios_from_descriptor:
    a live check of on-disk (or installed-binary) state, not a stored flag."""
    if environment.is_system or environment.platform in DOSBOX_PLATFORMS:
        from backend.service.utils.emulator_catalog import get_install_path as _get_install_path

        install_path = _get_install_path(environment.emulator_slug) if environment.emulator_slug else None
        if install_path is None:
            return False
        if environment.is_system:
            return True
    return _environment_files_present(environment.working_image_path, environment.base_image_path, require_working)


def _commit_environment(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "environment_items.slug" not in str(exc.orig):
            raise
        raise HTTPException(status_code=409, detail="Environment slug already exists.") from exc


def create_environment_item(body: EnvironmentItemCreate, db: Session) -> EnvironmentItem:
    from backend.core.logger import get_logger

    logger = get_logger(__name__)

    if body.platform not in PC_PLATFORMS:
        raise HTTPException(
            status_code=422, detail=f"Only PC platforms are supported: {', '.join(sorted(PC_PLATFORMS))}."
        )

    environment_data = body.model_dump()
    if body.base_image_path:
        environment_data["base_image_path"] = str(_validate_image_path(body.base_image_path))
    if body.working_image_path:
        environment_data["working_image_path"] = str(_validate_image_path(body.working_image_path))
        if body.platform in BOX86_PLATFORMS:
            require_disk_suffix(Path(environment_data["working_image_path"]))
        # A working_image_path supplied directly in the create request is the
        # pre-installed-HDD-image path (SCOPE.md P2's primary media path): the
        # OS is already present the moment it's registered, launch-ready
        # immediately. Do not set this for the installer-media path below
        # (working_image_path absent here, auto-provisioned as an empty VHD/
        # drive), that one genuinely is not installed until the user runs the
        # installer inside the emulator.
        environment_data["installed_at"] = datetime.now(timezone.utc)

    environment = EnvironmentItem(**environment_data)
    environment.config_path = _config_path(environment.platform, environment.working_image_path, body.config_path)
    if not environment.slug:
        # slugify can repeat hyphens and has no length limit. The spare 8 characters hold a numeric suffix.
        base = re.sub("-+", "-", slugify(environment.name, fallback="environment"))[: SLUG_MAX_LENGTH - 8]
        environment.slug = unique_slug(
            base.rstrip("-"),
            lambda s: (
                db.query(EnvironmentItem).filter(EnvironmentItem.slug == s).first() is not None
                or has_provisioned_disk(environment.platform, s)
            ),
            fallback="environment",
        )
    db.add(environment)
    _commit_environment(db)
    db.refresh(environment)

    if not environment.working_image_path and environment.platform in PROVISIONABLE_PLATFORMS:
        try:
            from backend.service.utils.vm import provision_environment

            _iso, working_path, config_path, _install_path, _rom_path = provision_environment(environment)
            if _iso and not environment.base_image_path:
                environment.base_image_path = _iso
            if working_path:
                environment.working_image_path = working_path
            if config_path:
                environment.config_path = config_path
            db.commit()
            db.refresh(environment)
        except Exception as exc:
            logger.error(
                "Auto-provisioning failed for environment %d (%s/%s): %s",
                environment.id,
                environment.platform,
                environment.slug,
                exc,
            )
            # Provisioning failed after the row was already committed above,
            # so delete it rather than leave a half-provisioned environment
            # (no working_image_path, but a real id) that looks like a normal,
            # healthy row to both the DB and the caller.
            db.delete(environment)
            db.commit()
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(
                status_code=409 if isinstance(exc, FileExistsError) else 500,
                detail=f"Environment provisioning failed: {exc}",
            ) from exc

    return environment


def _vm_image(raw: str) -> Path | None:
    """*raw* resolved, when it is inside emulators/86box/vms, else None."""
    from backend.core.settings import get_base_path

    if not Path(raw).is_absolute() or is_untrusted_remote_path(raw):
        return None
    try:
        vms = (get_base_path() / "emulators" / "86box" / "vms").resolve()
        resolved = resolve_under(vms, raw)
        sanitize_relative_path(resolved.relative_to(vms).as_posix())
    except OSError, ValueError:
        return None
    return resolved


def delete_environment_item(environment_id: int, token: str, db: Session) -> tuple[list[str], int]:
    """Delete the row and, when it is inside the VM folder and no other row uses
    it, the working image. Returns the paths removed and how many were left."""
    from backend.core.logger import get_audit_logger

    audit = get_audit_logger()

    if not _consume(token, "environment_item", environment_id, "delete"):
        raise HTTPException(status_code=400, detail="Invalid or expired confirmation token.")
    environment = db.get(EnvironmentItem, environment_id)
    if not environment:
        raise HTTPException(status_code=404, detail="Environment not found.")

    # Only a working image inside the 86Box VM folder is app-managed and safe to
    # remove. A user's own image anywhere else is left in place. base_image_path
    # is the user's original source image and is never modified or deleted by
    # the app (P2-4 "base is never modified"; 2026-07-05 DECISIONS.md notes
    # base/media images are "never mutated by the app, so they're never at
    # risk"), it is deliberately left untouched here.
    #
    # Path ownership is not just this row's problem: working_image_path has no
    # uniqueness constraint, so another Environment row could reference the same
    # file (e.g. a manually-set override via PATCH). Deleting the file out
    # from under a still-live Environment would be worse than leaving an orphan,
    # so the file is only removed if no other row still points at it.
    removed: list[str] = []
    working_path = environment.working_image_path
    if working_path:
        still_referenced = (
            db.query(EnvironmentItem)
            .filter(EnvironmentItem.id != environment_id, EnvironmentItem.working_image_path == working_path)
            .first()
            is not None
        )
        image = None if still_referenced else _vm_image(working_path)
        if image is None or not image.is_file():
            audit.info(
                "Environment %d delete: working image %r left on disk, %s.",
                environment_id,
                working_path,
                "used by another environment" if still_referenced else "not a file in the VM folder",
            )
        else:
            try:
                image.unlink()
                removed.append(working_path)
                audit.info("Deleted working image for environment %d: %r", environment_id, str(image))
            except OSError as exc:
                audit.warning(
                    "Could not delete working image %r for environment %d: %s",
                    working_path,
                    environment_id,
                    exc,
                )

    db.delete(environment)
    db.commit()
    return removed, int(bool(working_path)) - len(removed)


def update_environment_item(environment_id: int, body: EnvironmentItemUpdate, db: Session) -> EnvironmentItem:
    environment = db.get(EnvironmentItem, environment_id)
    if not environment:
        raise HTTPException(status_code=404, detail="Environment not found.")
    # exclude_unset (not exclude_none): a PATCH must distinguish "field absent
    # from the request" (leave untouched) from "field explicitly sent as null"
    # (clear it). exclude_none dropped every explicit-null field before
    # setattr ever ran, silently no-op'ing every clear-to-null PATCH for every
    # nullable field on this model (installed_at, working_image_path,
    # base_image_path, config_path, notes, ...), confirmed live in
    # EnvironmentDetail.tsx's edit form, which sends `... || null` for exactly
    # this purpose.
    updates = body.model_dump(exclude_unset=True)
    if "platform" in updates and updates["platform"] not in PC_PLATFORMS:
        raise HTTPException(
            status_code=422, detail=f"Only PC platforms are supported: {', '.join(sorted(PC_PLATFORMS))}."
        )
    # Only a non-empty path that differs from the stored one is validated, so a
    # resend never fails. Null or empty is a real clear. Launch refuses a bad path.
    for key in ("base_image_path", "working_image_path"):
        if updates.get(key) and updates[key] != getattr(environment, key):
            updates[key] = str(_validate_image_path(updates[key]))
    old = (environment.platform, environment.working_image_path)
    new = (updates.get("platform", old[0]), updates.get("working_image_path", old[1]))
    if (submitted := updates.pop("config_path", None)) or new != old:
        updates["config_path"] = _config_path(*new, submitted, environment.config_path)
    for key, value in updates.items():
        setattr(environment, key, value)
    _commit_environment(db)
    db.refresh(environment)
    return environment


def check_environment_item_health(environment: EnvironmentItem, db: Session) -> dict:
    """Live recompute, nothing persisted (status/last_health_check no longer
    exist on the model), this is now a read, not a write, but the route stays
    for the frontend's per-Environment "Check now" action."""
    present = compute_environment_presence(environment)

    if environment.is_system:
        from backend.service.utils.emulator_catalog import get_install_path as _get_install_path

        install_path = _get_install_path(environment.emulator_slug) if environment.emulator_slug else None
        return {
            "is_present": present,
            "binary_exists": install_path is not None,
            "binary_path": str(install_path) if install_path else None,
        }

    return {
        "is_present": present,
        "working_image_exists": bool(environment.working_image_path and Path(environment.working_image_path).is_file()),
        "base_image_exists": bool(environment.base_image_path and Path(environment.base_image_path).is_file()),
    }


def batch_health_check(db: Session) -> dict:
    """Live recompute over all user Environments, nothing persisted."""
    environments = db.query(EnvironmentItem).filter(EnvironmentItem.is_system.is_(False)).all()
    results = [
        {"id": environment.id, "is_present": compute_environment_presence(environment)} for environment in environments
    ]
    return {"results": results, "checked": len(results)}


def get_health_summary(db: Session) -> dict:
    from sqlalchemy import func, distinct as sa_distinct
    from backend.models.game import GameItemBundle, GameItem
    from backend.service.utils.emulator_catalog import (
        check_bios_presence,
        get_install_path,
        load_bios_requirements,
        load_catalog,
    )

    user_environments = db.query(EnvironmentItem).filter(EnvironmentItem.is_system.is_(False)).all()
    # Computed live (nothing persisted) so this always matches what
    # list_environment_items shows on the same page load, see
    # compute_environment_presence.
    environments_present = sum(1 for p in user_environments if compute_environment_presence(p))

    # "library total" = number of games (collections); a multi-disc set counts once.
    library_count = db.query(GameItemBundle).count()
    # Count actual per-collection Drive rows (mirrors get_drive_images_bytes, which
    # sums those same rows' image files).
    from backend.models.drive import Drive

    drive_count = db.query(Drive).count()
    extension_count = (
        db.query(func.count(sa_distinct(GameItem.file_type))).filter(GameItem.file_type.isnot(None)).scalar() or 0
    )

    catalog = load_catalog()
    emulator_total = len(catalog)
    emulator_installed = sum(1 for e in catalog if get_install_path(e["slug"]) is not None)

    bios_reqs = load_bios_requirements()
    bios_total = len(bios_reqs)
    bios_present = sum(
        1
        for b in bios_reqs
        if b.get("bios_path")
        and check_bios_presence(
            b["bios_path"],
            required_files=b.get("required_files"),
            required_glob=b.get("required_glob"),
            required_glob_excludes=b.get("required_glob_excludes"),
        )
    )

    from backend.models.rom_pack import RomPackItem

    rom_entries = [e for e in catalog if e.get("install_type") == "rom_pack"]
    rom_total = len(rom_entries)
    rom_pack_slugs = {e["slug"] for e in rom_entries}
    rom_installed = (
        db.query(RomPackItem).filter(RomPackItem.slug.in_(rom_pack_slugs), RomPackItem.is_present.is_(True)).count()
        if rom_pack_slugs
        else 0
    )

    return {
        "environments": {
            "total": len(user_environments),
            "present": environments_present,
        },
        "library": {"total": library_count},
        "drives": {"total": drive_count},
        "extensions": {"total": extension_count},
        "emulators": {"total": emulator_total, "installed": emulator_installed},
        "bios": {"total": bios_total, "present": bios_present},
        "rom_packs": {"total": rom_total, "installed": rom_installed},
    }


def _safe_file_size(path: str | None) -> int:
    if not path:
        return 0
    try:
        return os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        return 0


def get_drive_images_bytes(db: Session) -> int:
    from backend.models.drive import Drive

    return sum(_safe_file_size(d.image_path) for d in db.query(Drive).all())


def get_storage_stats(db: Session) -> dict:
    from backend.models.game import GameItem
    from backend.service.utils import settings as _settings
    from backend.service.utils.emulator_catalog import (
        get_settings_key as _get_settings_key,
        load_catalog as _load_catalog,
    )

    drive_images_bytes = get_drive_images_bytes(db)
    source_media_bytes = sum(_safe_file_size(item.file_path) for item in db.query(GameItem).all())
    os_images_bytes = sum(
        _safe_file_size(p.base_image_path) + _safe_file_size(p.working_image_path)
        for p in db.query(EnvironmentItem).all()
    )
    emulator_binaries_bytes = sum(
        _safe_file_size(_settings.get(_get_settings_key(e["slug"])) or "")
        for e in _load_catalog()
        if e.get("install_type") != "rom_pack"
    )

    return {
        "drive_images_bytes": drive_images_bytes,
        "source_media_bytes": source_media_bytes,
        "os_images_bytes": os_images_bytes,
        "emulator_binaries_bytes": emulator_binaries_bytes,
    }
