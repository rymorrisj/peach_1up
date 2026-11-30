import sys
from pathlib import Path
from urllib.parse import unquote

from backend.service.utils.media_extensions import ARCHIVE_EXTENSIONS, INLINE_IMAGE_TYPES, SERVABLE_MEDIA_EXTENSIONS
from backend.service.utils.path_utils import library_root, media_root, resolve_under, sanitize_relative_path

from backend.core.settings import init_settings

init_settings()

# init_settings() above must run before any import below that reads settings
# at module level (directly, or transitively through routes/middleware that
# call get_settings() at import time): get_settings() raises RuntimeError
# if settings are not yet initialised. Hence the imports below are deliberately
# not at the top of the file. pyproject.toml ignores E402 for this file.
from backend.core.logger import _is_dev, get_audit_logger, get_logger

logger = get_logger(__name__)

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.requests import Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.staticfiles import NotModifiedResponse


def resource_path(relative: str) -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / relative
    return Path(__file__).resolve().parent.parent / relative


from backend.api.middleware.security import (
    CSRFMiddleware,
    FirstRunGuardMiddleware,
    SecurityMiddleware,
    _LOCALHOST_ORIGINS,
    configure_cors,
)
from backend.api.middleware.request_logging import RequestLoggingMiddleware
from backend.api.routes import ROUTERS
from backend.core.lifespan import lifespan
from backend.constants_generated import APP_VERSION
from backend.core.database import get_db
from backend.core.dependencies import get_active_user
from backend.models.user import UserItem
from backend.service.media.file_access import file_visible_to

app = FastAPI(
    title="Peach 1UP",
    description="Preservation automation, REST API",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url="/api/docs" if _is_dev() else None,
    redoc_url="/api/redoc" if _is_dev() else None,
    openapi_url="/api/openapi.json" if _is_dev() else None,
    redirect_slashes=False,
)

# Middleware is applied in LIFO order (last-added = outermost = first to run).
# Execution order: RequestLogging → Security → CORS → CSRF → FirstRunGuard → router
# Security sits outside CORS so its Host check also covers preflight requests.
app.add_middleware(FirstRunGuardMiddleware)
app.add_middleware(CSRFMiddleware)
configure_cors(app)
app.add_middleware(SecurityMiddleware)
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
    relative = full_path.rstrip("/")
    # Disabled API docs URLs answer 404 instead of falling through to index.html.
    if app.openapi_url is None and relative in ("api/docs", "api/redoc", "api/openapi.json"):
        return Response(status_code=404)
    # An /api URL without ".." never touches disk here and gets index.html.
    if relative and not (relative.startswith("api/") and ".." not in relative):
        try:
            if "\x00" in unquote(relative):
                raise ValueError("Path contains a null byte.")
            # The server decodes once. This also refuses a double encoded escape.
            sanitize_relative_path(unquote(relative))
            asset = resolve_under(frontend_dist, *sanitize_relative_path(relative))
        except ValueError:
            get_audit_logger().warning("Refused unsafe frontend path %r", full_path)
            return Response(status_code=404)
        if asset.is_file():
            return FileResponse(asset)
    return FileResponse(frontend_dist / "index.html")
