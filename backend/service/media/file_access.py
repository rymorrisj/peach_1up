"""Which library files a user may reach: the ownership lookup behind
GET /media/{path}, and the one check for a path about to become cover art.

A file is owned by every row that stores it as cover art or as a media
item's file. Read models build /media URLs from those columns only, so a
file no row owns is never linked and is served to the owner account alone.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import and_, or_, true

from backend.core.dependencies import (
    get_filtered_app_items,
    get_filtered_game_item_bundles,
    get_filtered_media_item_bundles,
    get_filtered_media_items,
)
from backend.core.logger import get_logger
from backend.models.app import AppItem, AppItemBundle
from backend.models.game import GameItem, GameItemBundle
from backend.models.media import MediaItem, MediaItemBundle
from backend.service.media.file_cleanup import matching_row_ids, path_keys
from backend.service.utils.media_extensions import INLINE_IMAGE_TYPES
from backend.service.utils.path_utils import is_within_roots, normalise_path

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from backend.models.user import UserItem

_log = get_logger(__name__)

COVER_REJECTED = "This file cannot be used as cover art."
PATH_REJECTED = "This path cannot be used."

_OWNING_COLUMNS: dict[type, tuple[str, ...]] = {
    GameItem: ("cover_art_path",),
    AppItem: ("cover_art_path",),
    MediaItemBundle: ("cover_art_path",),
    MediaItem: ("file_path", "cover_art_path"),
}


def visible_rows(viewer: "UserItem", db: "Session") -> dict[type, object]:
    """Per owning model, the SQL criterion for the rows *viewer* may see."""

    def ids(query, model):
        return query.with_entities(model.id).subquery().select()

    return {
        GameItem: GameItem.game_item_bundle_id.in_(ids(get_filtered_game_item_bundles(viewer, db), GameItemBundle)),
        AppItem: AppItem.app_item_bundle_id.in_(ids(get_filtered_app_items(viewer, db), AppItemBundle)),
        MediaItemBundle: MediaItemBundle.id.in_(ids(get_filtered_media_item_bundles(viewer, db), MediaItemBundle)),
        MediaItem: MediaItem.id.in_(ids(get_filtered_media_items(viewer, db), MediaItem)),
    }


def _owned(resolved: Path, db: "Session", visible: dict[type, object]) -> bool:
    """True when a row passing *visible* owns *resolved*. Rows are narrowed in
    SQL, first to the exact stored string, then to the same file name, so
    path_keys only ever runs on those few."""
    raw = str(resolved)
    targets = path_keys(raw)
    narrowings = (lambda col: col == raw, lambda col: col.iendswith(resolved.name, autoescape=True))
    return any(
        matching_row_ids(
            db,
            model,
            columns,
            targets,
            and_(visible.get(model, true()), or_(*[narrow(getattr(model, name)) for name in columns])),
        )
        for narrow in narrowings
        for model, columns in _OWNING_COLUMNS.items()
    )


def file_visible_to(resolved: Path, viewer: "UserItem", db: "Session") -> bool:
    """True for the owner account, else when a row *viewer* may see owns the file."""
    return viewer.is_owner or _owned(resolved, db, visible_rows(viewer, db))


def file_hidden_from(resolved: Path, viewer: "UserItem", db: "Session") -> bool:
    """True when rows own the file but *viewer* may see none of them."""
    return not file_visible_to(resolved, viewer, db) and _owned(resolved, db, {})


def reject_hidden_path(raw: str, viewer: "UserItem", db: "Session") -> None:
    """422 when *raw* is a file only rows hidden from *viewer* own, so an
    import by path cannot adopt it. An unparseable path is left to the
    caller's own validation."""
    try:
        hidden = file_hidden_from(normalise_path(raw), viewer, db)
    except OSError, ValueError:
        return
    if hidden:
        _log.warning("Rejected hidden path %r", raw)
        raise HTTPException(status_code=422, detail=PATH_REJECTED)


def cover_rejected(raw: str) -> HTTPException:
    """The one response for an unusable cover path, so it never says why."""
    _log.warning("Rejected cover art path %r", raw)
    return HTTPException(status_code=422, detail=COVER_REJECTED)


def require_cover_file(raw: str, root: Callable[[], Path]) -> Path:
    """*raw* resolved, when it is an existing inline-servable image inside
    *root()*. Says nothing about visibility, see checked_cover_path.

    Raises:
        HTTPException: cover_rejected for every rejection, including a
            *root* that raises ValueError because it is not configured.
    """
    try:
        base = root()
        resolved = normalise_path(raw)
        if is_within_roots(resolved, [base]) and resolved.suffix.lower() in INLINE_IMAGE_TYPES and resolved.is_file():
            return resolved
    except OSError, ValueError:
        pass
    raise cover_rejected(raw)


def checked_cover_path(
    raw: Optional[str], root: Callable[[], Path], viewer: "UserItem", db: "Session"
) -> Optional[str]:
    """Client-supplied cover path to store. None or blank clears the cover;
    anything else must pass require_cover_file and be visible to *viewer*."""
    if raw is None or not raw.strip():
        return None
    resolved = require_cover_file(raw, root)
    if not file_visible_to(resolved, viewer, db):
        raise cover_rejected(raw)
    return str(resolved)
