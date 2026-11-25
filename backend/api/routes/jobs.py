"""Background-job status endpoints for the nav-bell notification centre.

Read-only view over core.jobs (upload finalization + large scans). A job
carries titles and import results, so a user sees only the jobs they created
and the owner account sees all. A job that is another user's, missing or
expired answers with the same 404. The creator's id is never returned.
"""

from fastapi import APIRouter, Depends, HTTPException

from backend.core import jobs
from backend.core.dependencies import get_active_user
from backend.models.user import UserItem

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


@router.get("")
def list_jobs(active_user: UserItem = Depends(get_active_user)):
    return jobs.list_recent(viewer=active_user)


@router.get("/{job_id}")
def get_job(job_id: str, active_user: UserItem = Depends(get_active_user)):
    job = jobs.get(job_id, viewer=active_user)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job
