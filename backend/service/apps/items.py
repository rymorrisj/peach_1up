from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select as _select
from sqlalchemy.orm import Session

from backend.models.app import (
    AppItemBundle,
    AppItemBundleCreate,
    AppItemBundleUpdate,
    AppItem,
    AppItemUpdate,
    derive_is_pc,
)
from backend.models.environment import EnvironmentItem
from backend.models.user import UserItem
from backend.service.games.items import validate_leaf_paths
from backend.service.media.delete import should_delete_media
from backend.service.media.file_cleanup import leaf_media_targets, remove_leaf_media
from backend.service.utils.confirmation_tokens import REJECTED_DETAIL, delete_binding
from backend.service.utils.confirmation_tokens import consume as _consume
from backend.service.utils.file_types import file_type_from_path
from backend.service.utils.path_utils import allowed_browse_roots, is_within_roots, library_domain_root, normalise_path
from backend.service.utils.slug_generator import unique_slug

# Apps have no dedicated APPS_PATH setting (see dev_docs), they share the
# same allowlisted source roots as everything else the file browser can
# point at (SOFTWARE_PATH plus the other configured library roots).


def _in_permitted_roots(resolved: Path) -> bool:
    return is_within_roots(resolved, allowed_browse_roots())


def _generate_app_slug(name: str, db: Session) -> str:
    return unique_slug(
        name,
        lambda s: db.query(AppItemBundle).filter(AppItemBundle.slug == s).first() is not None,
    )


def _enforce_environment_binding(collection: AppItemBundle) -> None:
    """Environment is strictly PC (doc 02 A5): console apps may never carry an
    environment_item_id. Mirrors backend/service/games/items.py's
    _enforce_environment_binding exactly.

    PC apps may have a null environment_item_id at this point (backfilled
    later / pre-launch-gated, same as PC Games); only the
    console+non-null combination is rejected here.
    """
    if not collection.is_pc and collection.environment_item_id is not None:
        raise HTTPException(
            status_code=422,
            detail="Console apps cannot have an environment_item_id; Environment is strictly PC.",
        )


def create_app_item_bundle(body: AppItemBundleCreate, db: Session) -> AppItemBundle:
    """Create an App collection-of-one from a single file or folder path.

    No smart-media platform detection runs here (unlike Software ingest), the
    caller supplies platform explicitly. environment_item_id is validated for
    existence only when provided (required for PC apps, forbidden for
    console apps, see _enforce_environment_binding).
    """
    if body.environment_item_id is not None and not db.get(EnvironmentItem, body.environment_item_id):
        raise HTTPException(status_code=404, detail="Environment not found.")

    try:
        resolved = normalise_path(body.file_path, tree=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not _in_permitted_roots(resolved):
        raise HTTPException(status_code=400, detail="Path is outside the permitted directories.")
    if not resolved.exists():
        raise HTTPException(status_code=400, detail="Path does not exist.")

    title = body.title.strip() or resolved.stem.replace("-", " ").title()
    slug = _generate_app_slug(title, db)

    is_file = resolved.is_file()
    collection = AppItemBundle(
        title=title,
        slug=slug,
        platform=body.platform,
        environment_item_id=body.environment_item_id,
        profile_item_id=body.profile_item_id,
    )
    _enforce_environment_binding(collection)
    db.add(collection)
    db.flush()

    leaf = AppItem(
        app_item_bundle_id=collection.id,
        file_path=str(resolved),
        executable_path=str(resolved) if is_file else None,
        folder_path=str(resolved.parent) if is_file else str(resolved),
        file_type=file_type_from_path(resolved),
        file_size_bytes=resolved.stat().st_size if is_file else None,
        original_name=resolved.name,
        # Never owned: create_app_item_bundle points at an existing path rather
        # than creating/renaming a directory for the item, so delete must
        # never rmtree it, mirrors SoftwareItem's folder_owned=False default
        # for the same "pre-existing, not ours" case.
        folder_owned=False,
    )
    db.add(leaf)
    db.flush()

    collection.launch_disk_id = leaf.id
    collection.display_disk_id = leaf.id
    db.commit()
    db.refresh(collection)
    return collection


def update_app_item_bundle(collection_id: int, body: AppItemBundleUpdate, db: Session) -> AppItemBundle:
    collection = db.get(AppItemBundle, collection_id)
    if not collection:
        raise HTTPException(status_code=404, detail="App collection not found.")

    fields = body.model_dump(exclude_unset=True)
    if fields.get("environment_item_id") is not None and not db.get(EnvironmentItem, fields["environment_item_id"]):
        raise HTTPException(status_code=404, detail="Environment not found.")
    for disk_field in ("display_disk_id", "launch_disk_id"):
        if fields.get(disk_field) is not None:
            leaf_ids = set(
                db.execute(_select(AppItem.id).where(AppItem.app_item_bundle_id == collection_id)).scalars().all()
            )
            if fields[disk_field] not in leaf_ids:
                raise HTTPException(status_code=422, detail="Item does not belong to this collection.")
    new_platform = fields.get("platform")
    if new_platform is not None and new_platform != collection.platform:
        from backend.service.utils.platform_defaults import rebind_for_platform_change

        rebind_for_platform_change(collection.profile_item_id, collection.environment_item_id, fields, new_platform, db)
    for key, value in fields.items():
        setattr(collection, key, value)
    if "platform" in fields:
        # setattr bypasses AppItemBundle._validate_is_pc (no validate_assignment)
        # , re-derive explicitly whenever platform changes, mirrors
        # update_library_collection's identical re-derivation for GameItemBundle.
        collection.is_pc = derive_is_pc(collection.platform)
    _enforce_environment_binding(collection)
    db.commit()
    db.refresh(collection)
    return collection


def update_app_leaf(collection_id: int, leaf_id: int, body: AppItemUpdate, viewer: UserItem, db: Session) -> AppItem:
    leaf = db.get(AppItem, leaf_id)
    if not leaf or leaf.app_item_bundle_id != collection_id:
        raise HTTPException(status_code=404, detail="App item not found.")
    fields = body.model_dump(exclude_unset=True)
    validate_leaf_paths(fields, _in_permitted_roots, viewer, db)
    for key, value in fields.items():
        setattr(leaf, key, value)
    db.commit()
    db.refresh(leaf)
    return leaf


def delete_app_item_bundle(
    collection_id: int,
    token: str,
    db: Session,
    *,
    user_id: int,
    delete_media: bool | None = None,
) -> tuple[list[str], int]:
    """Delete one app collection after consuming its confirmation token, which
    must have been issued to *user_id* for the same *delete_media* value and
    the same leaves. Returns the media paths removed from disk and how many
    targets were left on disk (outside the root, or still used by a row).

    *delete_media* overrides the delete-media decision for this call only
    (None falls back to the collection's override, then the global setting),
    and is never persisted. Media is removed only after the commit, and only
    inside the apps library root (apps may be registered from any allowed
    drive, but a delete never reaches outside library/software/apps/).
    """
    collection = db.get(AppItemBundle, collection_id)
    if not collection:
        raise HTTPException(status_code=404, detail="App collection not found.")
    bind = delete_binding(user_id, delete_media, [leaf.id for leaf in collection.items])
    if not _consume(token, "app_item_bundle", collection_id, bind=bind):
        raise HTTPException(status_code=400, detail=REJECTED_DETAIL)

    # Read before the commit: the leaves are gone after it.
    delete_files = should_delete_media(delete_media if delete_media is not None else collection.delete_media_override)
    targets = leaf_media_targets(collection.items) if delete_files else []
    media_root = library_domain_root("apps") if targets else None

    # Remove the collection-owned drive row and its on-disk FAT16 image before
    # deleting the collection, so the image file is never orphaned (the FK
    # cascade only drops the DB row, not the file). Mirrors
    # library/items.py::delete_library_collection. No-op for collections
    # without a drive (the common case for non-DOS Apps).
    from backend.service.utils.drive_utils import delete_drive_for_collection

    delete_drive_for_collection(collection, db)

    # MediaLink carries no DB-level FK to app_item_bundles (a polymorphic
    # entity_id cannot FK to multiple target tables), so there is no
    # ON DELETE CASCADE for it, unlike the leaf rows below. Clean it up
    # explicitly, mirrors library/items.py::delete_library_collection.
    from backend.models.media import delete_links_for

    delete_links_for("app_item_bundle", collection_id, db)

    db.delete(collection)  # ON DELETE CASCADE removes the leaf rows
    db.commit()
    removed = remove_leaf_media(targets, media_root, db) if targets else []
    return removed, len(targets) - len(removed)
