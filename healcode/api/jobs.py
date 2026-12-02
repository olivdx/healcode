from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.api.projects import get_project_or_404
from healcode.auth.deps import current_user
from healcode.db.models import (
    ACTIVE_JOB_STATES,
    ErrorGroup,
    FixJob,
    GroupStatus,
    JobAttempt,
    JobState,
    User,
)
from healcode.db.session import get_session
from healcode.ingest.service import EnqueueError, JobConflictError, start_fix_job

router = APIRouter()

BLOCKING_GROUP_STATES = {GroupStatus.pr_open, GroupStatus.branch_pushed}


def job_json(j: FixJob) -> dict[str, Any]:
    return {
        "id": str(j.id),
        "group_id": str(j.group_id),
        "project_id": str(j.project_id),
        "state": j.state.value,
        "branch": j.branch,
        "base_sha": j.base_sha,
        "pr_url": j.pr_url,
        "failure_reason": j.failure_reason,
        "attempts": j.attempts,
        "created_at": j.created_at.isoformat(),
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
    }


async def _get_job_or_404(session: AsyncSession, job_id: UUID) -> FixJob:
    job = await session.get(FixJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


class FixConflict(Exception):
    """A manual fix cannot start (group in review or a job is already active)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


async def manual_fix_group(
    enqueue: Callable[[UUID], Awaitable[None]], session: AsyncSession, group: ErrorGroup
) -> FixJob:
    """Start a manual fix job. Raises FixConflict / EnqueueError."""
    if group.status in BLOCKING_GROUP_STATES:
        raise FixConflict("group already has a fix in review")
    active = (
        await session.execute(
            select(func.count())
            .select_from(FixJob)
            .where(FixJob.group_id == group.id, FixJob.state.in_(ACTIVE_JOB_STATES))
        )
    ).scalar_one()
    if active:
        raise FixConflict("a job is already active for this group")
    try:
        return await start_fix_job(session, group, enqueue)
    except JobConflictError:
        raise FixConflict("a job is already active for this group") from None


async def _manual_fix(request: Request, session: AsyncSession, group: ErrorGroup):
    try:
        job = await manual_fix_group(request.app.state.enqueue, session, group)
    except FixConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail)
    except EnqueueError:
        return JSONResponse(
            status_code=503, content={"status": "error", "reason": "enqueue_failed"}
        )
    return JSONResponse(status_code=202, content=job_json(job))


async def _before_cancel_update() -> None:
    """Test seam: runs after the job was read and before the conditional update."""


@router.get("/projects/{project_id}/jobs")
async def list_jobs(
    project_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    await get_project_or_404(session, project_id)
    rows = (
        await session.execute(
            select(FixJob)
            .where(FixJob.project_id == project_id)
            .order_by(FixJob.created_at.desc(), FixJob.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [job_json(j) for j in rows]


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: UUID,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    job = await _get_job_or_404(session, job_id)
    attempts = (
        await session.execute(
            select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.n)
        )
    ).scalars()
    return {
        **job_json(job),
        "attempts_detail": [
            {
                "id": str(a.id),
                "n": a.n,
                "proposal": a.proposal,
                "patch_diff": a.patch_diff,
                "error": a.error,
            }
            for a in attempts
        ],
    }


@router.post("/projects/{project_id}/errors/{group_id}/fix")
async def manual_fix(
    project_id: UUID,
    group_id: UUID,
    request: Request,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    await get_project_or_404(session, project_id)
    group = await session.get(ErrorGroup, group_id)
    if group is None or group.project_id != project_id:
        raise HTTPException(status_code=404, detail="error group not found")
    return await _manual_fix(request, session, group)


@router.post("/jobs/{job_id}/retry")
async def retry_job(
    job_id: UUID,
    request: Request,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    job = await _get_job_or_404(session, job_id)
    group = await session.get(ErrorGroup, job.group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="error group not found")
    return await _manual_fix(request, session, group)


class CancelConflict(Exception):
    """Only queued jobs can be cancelled."""


async def cancel_queued_job(session: AsyncSession, job: FixJob) -> None:
    """Cancel a QUEUED job. Raises CancelConflict (after rollback) if a worker moved it on."""
    await _before_cancel_update()
    # Conditional update: a worker that already moved the job on must win.
    result = await session.execute(
        update(FixJob)
        .where(FixJob.id == job.id, FixJob.state == JobState.QUEUED)
        .values(state=JobState.CANCELLED, finished_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        await session.rollback()
        raise CancelConflict("only queued jobs can be cancelled")
    group = await session.get(ErrorGroup, job.group_id)
    if group is not None and group.status == GroupStatus.fixing:
        group.status = GroupStatus.open
    await session.commit()
    await session.refresh(job)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: UUID,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    job = await _get_job_or_404(session, job_id)
    try:
        await cancel_queued_job(session, job)
    except CancelConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return job_json(job)
