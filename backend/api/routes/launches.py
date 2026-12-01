from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.core.database import get_db
from backend.core.dependencies import (
    get_active_user,
    get_filtered_app_item,
    get_filtered_game_item_bundle,
    require_owner_or_admin,
    require_permission,
)
from backend.core.logger import get_logger
from backend.models import EnvironmentItem, LaunchHistory, ProfileItem
from backend.models.launch_history import LaunchHistoryRead
from backend.models.user import UserItem
from backend.service.launch import coordinator as svc
from backend.service.launch.history import (
    filter_visible_launch_targets,
    launch_target_visible,
    scope_launch_query,
    user_can_view_launch,
)
from backend.service.utils.emulator_catalog import resolve_container_enabled
from backend.service.utils.platform_defaults import defaults_for_platform, lookup_default_profile

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["launches"])


def _check_launch_profile(chosen: int | None, platform: str, linked: int | None, user: UserItem, db: Session) -> None:
    """422 a profile for another emulator or platform; 403 a non-admin choosing one not linked or default."""
    profile = db.get(ProfileItem, chosen) if chosen and chosen != linked else None
    if profile is None:
        return  # no override, the item's own profile, or an unknown id (the coordinator 404s it)
    emulator, _ = defaults_for_platform(platform)
    if (profile.emulator_slug, profile.platform) != (emulator, platform):
        raise HTTPException(status_code=422, detail="This profile is for a different emulator or platform.")
    if not (user.is_owner or user.is_admin) and profile.id != lookup_default_profile(emulator, platform, db):
        raise HTTPException(status_code=403, detail="Permission denied: requires owner or admin for this profile.")


class LaunchRequest(BaseModel):
    profile_item_id: int | None = None


class LaunchResponse(BaseModel):
    launch_history_id: int
    warnings: list[str] = []
    launch_review_flagged: bool = False


@router.post("/game-item-bundle/{collection_id}/launch", status_code=202, response_model=LaunchResponse)
async def launch_collection(
    collection_id: int,
    body: LaunchRequest = LaunchRequest(),
    db: Session = Depends(get_db),
    active_user: UserItem = require_permission("can_launch_media"),
):
    # get_filtered_game_item_bundle enforces the caller's restriction/rating filters and 404s otherwise.
    collection = get_filtered_game_item_bundle(collection_id, active_user, db)
    _check_launch_profile(body.profile_item_id, collection.platform, collection.profile_item_id, active_user, db)
    result = await svc.launch_collection(collection.id, body.profile_item_id, db)
    return LaunchResponse(
        launch_history_id=result.history_id,
        warnings=result.warnings,
        launch_review_flagged=result.launch_review_flagged,
    )


@router.post("/app-item-bundle/{collection_id}/launch", status_code=202, response_model=LaunchResponse)
async def launch_app_collection(
    collection_id: int,
    body: LaunchRequest = LaunchRequest(),
    db: Session = Depends(get_db),
    active_user: UserItem = require_permission("can_launch_media"),
):
    # get_filtered_app_item enforces the caller's manual-blocklist restriction and 404s
    # otherwise. No rating/ceiling filter, Apps have no content_rating concept
    # (backend/models/app.py).
    collection = get_filtered_app_item(collection_id, active_user, db)
    _check_launch_profile(body.profile_item_id, collection.platform, collection.profile_item_id, active_user, db)
    result = await svc.launch_app_collection(collection.id, body.profile_item_id, db)
    return LaunchResponse(
        launch_history_id=result.history_id,
        warnings=result.warnings,
        launch_review_flagged=result.launch_review_flagged,
    )


@router.post("/environment-items/{id}/launch", status_code=202, response_model=LaunchResponse)
async def launch_environment(
    id: int,
    body: LaunchRequest = LaunchRequest(),
    db: Session = Depends(get_db),
    active_user: UserItem = require_permission("can_launch_media"),
):
    environment = db.get(EnvironmentItem, id)
    if not environment:
        raise HTTPException(status_code=404, detail="Environment not found.")
    _check_launch_profile(body.profile_item_id, environment.platform, environment.profile_item_id, active_user, db)
    logger.info("launch_environment route: id=%d platform=%s", id, environment.platform)
    try:
        result = await svc.launch_environment(environment, body.profile_item_id, db)
    except HTTPException:
        raise
    except Exception:
        logger.exception("launch_environment route unhandled exception: id=%d", id)
        raise
    return LaunchResponse(
        launch_history_id=result.history_id,
        warnings=result.warnings,
        launch_review_flagged=result.launch_review_flagged,
    )


def _scoped_launch_history(db: Session, active_user: UserItem, q, limit: int) -> list[LaunchHistory]:
    # Scoped: owner/admin see all, other users see only launches attributable to
    # them (their profiles) or unattributed shared launches. See scope_launch_query.
    # Then rows for a game/app the caller cannot see are dropped, so a hidden
    # id's history reads exactly like a missing id's (an empty list).
    q = scope_launch_query(q, active_user)
    q = filter_visible_launch_targets(q, active_user, db)
    return q.order_by(LaunchHistory.started_at.desc()).limit(limit).all()


@router.get("/game-item-bundle/{collection_id}/launches", response_model=list[LaunchHistoryRead])
def list_collection_launches(
    collection_id: int,
    db: Session = Depends(get_db),
    active_user: UserItem = Depends(get_active_user),
):
    q = db.query(LaunchHistory).filter(LaunchHistory.game_item_bundle_id == collection_id)
    return _scoped_launch_history(db, active_user, q, limit=20)


@router.get("/launches", response_model=list[LaunchHistoryRead])
def list_launches(
    target_id: Optional[int] = Query(default=None),
    target_type: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    active_user: UserItem = Depends(get_active_user),
):
    q = db.query(LaunchHistory)
    if target_id is not None and target_type is not None:
        if target_type == "environment_item":
            q = q.filter(LaunchHistory.environment_item_id == target_id)
        elif target_type == "game_item_bundle":
            q = q.filter(LaunchHistory.game_item_bundle_id == target_id)
        elif target_type == "app_item_bundle":
            q = q.filter(LaunchHistory.app_item_bundle_id == target_id)
        else:
            raise HTTPException(status_code=422, detail=f"Unknown target_type: {target_type!r}")
    return _scoped_launch_history(db, active_user, q, limit=50)


class BulkDeleteLaunchesBody(BaseModel):
    ids: list[int] = []


@router.delete("/launches", status_code=200)
def delete_launches(
    body: BulkDeleteLaunchesBody,
    db: Session = Depends(get_db),
    _: UserItem = Depends(require_owner_or_admin),
):
    """Delete launch history rows by id. Owner/admin only. An empty id list is a
    no-op (returns deleted=0), not an error. Serves both the single-record and
    multi-record ("delete these N checked") UI flows from one endpoint."""
    if not body.ids:
        return {"deleted": 0}
    deleted = db.query(LaunchHistory).filter(LaunchHistory.id.in_(body.ids)).delete(synchronize_session=False)
    db.commit()
    return {"deleted": deleted}


@router.get("/launches/{history_id}", response_model=LaunchHistoryRead)
def get_launch(
    history_id: int,
    db: Session = Depends(get_db),
    active_user: UserItem = Depends(get_active_user),
):
    record = db.get(LaunchHistory, history_id)
    # Return 404 (not 403) when the record exists but isn't the caller's, so a
    # non-admin can't probe which launch ids exist for other users.
    if (
        not record
        or not user_can_view_launch(record, active_user, db)
        or not launch_target_visible(record, active_user, db)
    ):
        raise HTTPException(status_code=404, detail="Launch record not found.")

    # container_moniker is computed here, not stored, see the field comment on
    # LaunchHistoryRead. Only populated when this specific launch actually
    # resolves to container_enabled=True, Job-Object-only launches keep it None.
    profile = db.get(ProfileItem, record.profile_item_id) if record.profile_item_id is not None else None
    profile_override = profile.container_enabled if profile is not None else None
    container_moniker: Optional[str] = None
    if resolve_container_enabled(record.emulator_slug, profile_override):
        from backend.service.utils.host_os.windows.app_container import build_container_moniker

        user_item_id = profile.user_item_id if profile is not None else None
        container_moniker = build_container_moniker(record.emulator_slug, user_item_id)

    result = LaunchHistoryRead.model_validate(record)
    result.container_moniker = container_moniker
    return result


@router.post("/launches/{history_id}/stop", status_code=200)
def stop_launch(
    history_id: int,
    db: Session = Depends(get_db),
    active_user: UserItem = require_permission("can_launch_media"),
):
    # A launch of a hidden game/app 404s like a missing record, so the
    # {stopped} answer cannot confirm a hidden title is running.
    record = db.get(LaunchHistory, history_id)
    if record is not None and not launch_target_visible(record, active_user, db):
        raise HTTPException(status_code=404, detail="Launch record not found.")
    return svc.stop_launch(history_id, active_user, db)
