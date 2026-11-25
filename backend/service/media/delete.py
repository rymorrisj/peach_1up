"""Media item and bundle delete (MED-17).

Mirrors game delete's delete_media handling: the caller's per-delete choice
wins, else the global delete_media_on_removal setting. When files are to be
removed, only app-owned files no other row uses are removed
(file_cleanup.removable_media_files), every cover pointing at them is
cleared in the same transaction, and the unlink happens after the commit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from pydantic import BaseModel

from backend.core.logger import get_audit_logger
from backend.service.media.file_cleanup import (
    clear_cover_references,
    matching_row_ids,
    path_keys,
    removable_media_files,
    remove_files,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from backend.models.media import MediaItem, MediaItemBundle
    from backend.models.user import UserItem

_audit = get_audit_logger()


class MediaDeletePreview(BaseModel):
    """What a delete with files removed would do, for the confirm dialog."""

    file_count: int
    removable_file_count: int
    game_cover_count: int
    app_cover_count: int
    media_cover_count: int


def should_delete_media(delete_media: Optional[bool]) -> bool:
    if delete_media is not None:
        return delete_media
    from backend.core.settings import get_settings

    return bool(get_settings().get("delete_media_on_removal", False))


def log_delete(user: "UserItem", resource: str, resource_id: int, removed: list[str]) -> None:
    """Audit line for a destructive delete: who, what, and how many files."""
    _audit.info(
        "Destructive operation: user %s deleted %s %s, %d file(s) removed from disk",
        user.id,
        resource,
        resource_id,
        len(removed),
    )


def _scope(item: Optional["MediaItem"], bundle: Optional["MediaItemBundle"]) -> list["MediaItem"]:
    return list(bundle.items) if bundle is not None else [item]


def scope_ids(item: Optional["MediaItem"], bundle: Optional["MediaItemBundle"]) -> list[int]:
    """Ids of the MediaItems a delete of *item* or *bundle* covers."""
    return [i.id for i in _scope(item, bundle)]


def delete_preview(
    db: "Session",
    *,
    viewer: "UserItem",
    item: Optional["MediaItem"] = None,
    bundle: Optional["MediaItemBundle"] = None,
) -> MediaDeletePreview:
    """Game and app cover counts only include rows *viewer* may see. The
    delete itself still clears covers on every affected row."""
    from backend.core.dependencies import get_filtered_app_items, get_filtered_game_item_bundles
    from backend.models.app import AppItem, AppItemBundle
    from backend.models.game import GameItem, GameItemBundle
    from backend.models.media import MediaItem, MediaItemBundle

    items = _scope(item, bundle)
    ids = {i.id for i in items}
    paths = {i.file_path for i in items if i.file_path}
    removable = removable_media_files(paths, ids, db)
    targets: set[str] = set()
    for raw in removable:
        targets |= path_keys(raw)
    game_visible = GameItem.game_item_bundle_id.in_(
        get_filtered_game_item_bundles(viewer, db).with_entities(GameItemBundle.id).scalar_subquery()
    )
    app_visible = AppItem.app_item_bundle_id.in_(
        get_filtered_app_items(viewer, db).with_entities(AppItemBundle.id).scalar_subquery()
    )
    game_covers = len(matching_row_ids(db, GameItem, ("cover_art_path",), targets, game_visible))
    app_covers = len(matching_row_ids(db, AppItem, ("cover_art_path",), targets, app_visible))
    bundle_ids = matching_row_ids(db, MediaItemBundle, ("cover_art_path",), targets)
    if bundle is not None:
        bundle_ids.discard(bundle.id)
    media_covers = len(bundle_ids) + len(matching_row_ids(db, MediaItem, ("cover_art_path",), targets) - ids)
    return MediaDeletePreview(
        file_count=len(paths),
        removable_file_count=len(removable),
        game_cover_count=game_covers,
        app_cover_count=app_covers,
        media_cover_count=media_covers,
    )


def delete_media_entity(
    db: "Session",
    *,
    item: Optional["MediaItem"] = None,
    bundle: Optional["MediaItemBundle"] = None,
    delete_files: bool,
) -> list[str]:
    """Delete one item or one bundle (with its items) and its MediaLink
    rows in one commit; with *delete_files*, also clear covers that point at
    the removed files and unlink them after the commit. Returns the paths
    actually removed."""
    from backend.models.media import delete_links_for

    items = _scope(item, bundle)
    ids = {i.id for i in items}
    doomed = removable_media_files([i.file_path for i in items], ids, db) if delete_files else []
    try:
        if doomed:
            clear_cover_references(doomed, db)
        for i in items:
            delete_links_for("media_item", i.id, db)
        if bundle is not None:
            delete_links_for("media_item_bundle", bundle.id, db)
            db.delete(bundle)
        else:
            db.delete(item)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return remove_files(doomed, db)
