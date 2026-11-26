import sys
from pathlib import Path

from backend.service.utils.media_extensions import ARCHIVE_EXTENSIONS, INLINE_IMAGE_TYPES, SERVABLE_MEDIA_EXTENSIONS
from backend.service.utils.path_utils import library_root, media_root, resolve_under, sanitize_relative_path

from backend.core.settings import init_settings

init_settings()

# init_settings() above must run before any import below that reads settings
# at module level (directly, or transitively through routes/middleware that
# call get_settings() at import time): get_settings() raises RuntimeError
# if settings are not yet initialised. Hence the imports below are deliberately
# not at the top of the file; each is noqa'd rather than reordered.
from backend.core.logger import get_logger  # noqa: E402

logger = get_logger(__name__)

from fastapi import Depends, FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse, Response  # noqa: E402
from fastapi.requests import Request  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from starlette.staticfiles import NotModifiedResponse  # noqa: E402


def resource_path(relative: str) -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / relative
    return Path(__file__).resolve().parent.parent / relative


from backend.api.middleware.security import (  # noqa: E402
    CSRFMiddleware,
    FirstRunGuardMiddleware,
    SecurityMiddleware,
    _LOCALHOST_ORIGINS,
    configure_cors,
)
from backend.api.middleware.request_logging import RequestLoggingMiddleware  # noqa: E402
from backend.api.routes import ROUTERS  # noqa: E402
from backend.core.lifespan import lifespan  # noqa: E402
from backend.constants_generated import APP_VERSION  # noqa: E402
from backend.core.database import get_db  # noqa: E402
from backend.core.dependencies import get_active_user  # noqa: E402
from backend.models.user import UserItem  # noqa: E402
from backend.service.media.file_access import file_visible_to  # noqa: E402

app = FastAPI(
    title="Peach 1UP",
    description="Preservation automation, REST API",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    redirect_slashes=False,
)

# Middleware is applied in LIFO order (last-added = outermost = first to run).
# Execution order: RequestLogging → CORS → Security → CSRF → FirstRunGuard → router
app.add_middleware(FirstRunGuardMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(SecurityMiddleware)
configure_cors(app)
app.add_middleware(RequestLoggingMiddleware)

for _router in ROUTERS:
    app.include_router(_router)


# Only its is_not_modified() is used, to reuse Starlette's If-None-Match and
# If-Modified-Since handling. It serves nothing: no directory is configured.
_static_files = StaticFiles(check_dir=False)


def _is_under_media_root(resolved: Path) -> bool:
    try:
        return resolved.is_relative_to(media_root())
    except ValueError:
        return False


@app.get("/media/{file_path:path}", include_in_schema=False)
def serve_media(
    file_path: str,
    request: Request,
    db: Session = Depends(get_db),
    active_user: UserItem = Depends(get_active_user),
):
    from backend.core.settings import get_settings

    svc = get_settings()
    allow_network = svc.get("ALLOW_NETWORK_ACCESS", False)
    client_host = request.client.host if request.client else "unknown"
    if client_host not in _LOCALHOST_ORIGINS and not allow_network:
        return Response(status_code=403, content="Remote access is disabled.")
    # Read fresh on every request: LIBRARY_PATH can change at runtime, and
    # cover_art_url (models/game.py) is computed per read against the same root.
    try:
        root = library_root()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    # Validate the URL path's segments lexically BEFORE joining it onto the
    # root: an absolute, UNC or drive-letter component would replace
    # the root outright in the join, and resolving that (a \\host\share
    # UNC path) opens an SMB connection before any containment check runs
    # (MED-10). sanitize_relative_path rejects empty, ".", "..", drive and
    # "~" segments; resolve_under then re-checks containment after symlinks.
    try:
        resolved = resolve_under(root, *sanitize_relative_path(file_path))
    except ValueError:
        return Response(status_code=404)
    ext = resolved.suffix.lower()
    if ext not in SERVABLE_MEDIA_EXTENSIONS or not resolved.is_file():
        return Response(status_code=404)
    if ext in ARCHIVE_EXTENSIONS and not _is_under_media_root(resolved):
        return Response(status_code=404)
    # Hidden, unowned and missing files answer alike.
    if not file_visible_to(resolved, active_user, db):
        return Response(status_code=404)
    # MED-11: never let the browser second-guess the type, and only plain
    # raster images render inline from our origin. Everything else downloads.
    # no-cache keeps the ETag but forces revalidation, so the visibility check
    # above runs again before a shared browser reuses a copy.
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"}
    if ext in INLINE_IMAGE_TYPES:
        kind = {"media_type": INLINE_IMAGE_TYPES[ext]}
    else:
        kind = {"filename": resolved.name, "content_disposition_type": "attachment"}
    # stat_result makes the ETag available now rather than at send time. A 304 is
    # only decided here, after every check above has passed.
    response = FileResponse(resolved, headers=headers, stat_result=resolved.stat(), **kind)
    if request.headers.get("if-none-match", "").strip() == "*" or _static_files.is_not_modified(
        response.headers, request.headers
    ):
        return NotModifiedResponse(response.headers)
    return response


frontend_dist = resource_path("frontend/dist")
logger.debug("[PEACH] frozen=%s", getattr(sys, "frozen", False))
logger.debug("[PEACH] _MEIPASS=%s", getattr(sys, "_MEIPASS", "N/A"))
logger.debug("[PEACH] frontend_dist=%s", frontend_dist)
logger.debug("[PEACH] exists=%s", frontend_dist.exists())

# Starlette's router dispatches to the first route whose .matches() returns a
# FULL match (see starlette.routing.Router.app), in registration order, so
# this path mount must be registered before the "/{full_path:path}" catch-all
# below, otherwise the catch-all (registered first) would win and the docs
# sub-app would never be reached.
#
# Path-based mount, not Host()-based: a Host() route matches the ENTIRE
# request by hostname with no path discrimination, so registering it for
# 127.0.0.1 (the packaged app's own browser target, see
# backend/core/lifespan.py) sent every request, including "/", to the docs
# StaticFiles app instead of the real application. Docs and the app now
# share one host:port, distinguished by the "/docs" path prefix only.
docs_dist = resource_path("docs/build")
app.mount("/docs", app=StaticFiles(directory=str(docs_dist), html=True, check_dir=False))


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    asset = frontend_dist / full_path
    if asset.exists() and asset.is_file():
        return FileResponse(str(asset))
    index = frontend_dist / "index.html"
    return FileResponse(str(index))
