"""In-memory background-job registry, the entry point for work that outlives
the request that started it (large upload finalization, large library scans,
metadata Accept All) and needs to surface progress in the nav-bell notification
centre.

In-memory only (lost on restart), matching install_registry / process_registry /
rate_limit, the goal is live progress for the current session, not a durable
history. Thread-safe: background tasks mutate jobs from a worker thread while the
`GET /api/v1/jobs` poll reads them from the event loop.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from backend.models.user import UserItem

JobKind = Literal["upload", "scan", "metadata_apply"]
JobStatus = Literal["processing", "cancelling", "done", "error", "cancelled"]

_lock = threading.Lock()
_jobs: dict[str, dict[str, Any]] = {}

# Cancellation flags, keyed by job_id. Kept out of the _jobs dict itself since
# threading.Event isn't JSON-serializable and job dicts are returned as-is by
# the /api/v1/jobs routes.
_cancel_events: dict[str, threading.Event] = {}

# Creating user id, keyed by job_id. Kept out of the job dicts so it never reaches a response.
_owners: dict[str, int] = {}

# Finished (done/error/cancelled) jobs linger this long so the UI can show the
# final state and the user can open/dismiss it, then they're swept to bound memory.
_RETAIN_SECONDS = 3600.0


def create(kind: JobKind, message: str = "", *, user_id: int, meta: dict[str, Any] | None = None) -> str:
    """Register a new processing job owned by *user_id* and return its id.
    *meta* is free-form per-kind detail (counts, a label, a structured error)
    that update() merges into."""
    job_id = uuid.uuid4().hex
    now = time.time()
    with _lock:
        _sweep_locked(now)
        _jobs[job_id] = {
            "id": job_id,
            "kind": kind,
            "status": "processing",
            "progress": 0.0,
            "message": message,
            "result": None,
            "error": None,
            "meta": dict(meta) if meta else {},
            "created_at": now,
            "updated_at": now,
        }
        _cancel_events[job_id] = threading.Event()
        _owners[job_id] = user_id
    return job_id


def request_cancel(job_id: str) -> dict[str, Any] | None:
    """Flag *job_id* for cooperative cancellation and mark it 'cancelling'.

    Returns the updated job dict, or None if the job doesn't exist or is no
    longer in flight (cancellation only applies to a 'processing' job, it is
    not retroactive against one that already finished).
    """
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job["status"] != "processing":
            return None
        job["status"] = "cancelling"
        job["message"] = f"{job['message']}, cancelling…" if job["message"] else "Cancelling…"
        job["updated_at"] = time.time()
        result = dict(job)
    event = _cancel_events.get(job_id)
    if event is not None:
        event.set()
    return result


def cancel_requested(job_id: str) -> bool:
    """Cheap, non-blocking check a running job loop calls periodically."""
    event = _cancel_events.get(job_id)
    return event.is_set() if event is not None else False


def cancel(job_id: str, message: str | None = None) -> None:
    """Mark *job_id* as cancelled (terminal state). Called by the job's own
    loop once it has actually stopped work, mirrors complete()/fail()."""
    _finish(job_id, "cancelled", message=message)


def update(
    job_id: str,
    *,
    progress: float | None = None,
    message: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    """Update progress (clamped 0..1), the human-readable message and/or merge
    keys into meta. No-op if the job was already swept."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if progress is not None:
            job["progress"] = max(0.0, min(1.0, progress))
        if message is not None:
            job["message"] = message
        if meta:
            job["meta"] = {**job["meta"], **meta}
        job["updated_at"] = time.time()


def complete(job_id: str, *, result: Any = None, message: str | None = None) -> None:
    _finish(job_id, "done", result=result, message=message)


def fail(job_id: str, error: str) -> None:
    _finish(job_id, "error", error=error, message=error)


def _finish(
    job_id: str, status: JobStatus, *, result: Any = None, error: str | None = None, message: str | None = None
) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["status"] = status
        if status == "done":
            job["progress"] = 1.0
        job["result"] = result
        job["error"] = error
        if message is not None:
            job["message"] = message
        job["updated_at"] = time.time()


def _visible_locked(job_id: str, viewer: UserItem | None) -> bool:
    """*viewer* created the job or is the owner. None is an internal unfiltered read."""
    return viewer is None or viewer.is_owner or _owners.get(job_id) == viewer.id


def get(job_id: str, viewer: UserItem | None = None) -> dict[str, Any] | None:
    """The job, or None when it is missing, expired or not visible to *viewer*
    (the three cases are indistinguishable)."""
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job and _visible_locked(job_id, viewer) else None


def list_recent(viewer: UserItem | None = None) -> list[dict[str, Any]]:
    """Active jobs plus recently-finished ones visible to *viewer*, oldest first."""
    now = time.time()
    with _lock:
        _sweep_locked(now)
        ordered = sorted(_jobs.values(), key=lambda j: j["created_at"])
        return [dict(j) for j in ordered if _visible_locked(j["id"], viewer)]


def _sweep_locked(now: float) -> None:
    stale = [jid for jid, j in _jobs.items() if j["status"] != "processing" and now - j["updated_at"] > _RETAIN_SECONDS]
    for jid in stale:
        _jobs.pop(jid, None)
        _cancel_events.pop(jid, None)
        _owners.pop(jid, None)
