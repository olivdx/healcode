import hashlib
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.db.models import (
    ACTIVE_JOB_STATES,
    ErrorEvent as ErrorEventRow,
    ErrorGroup,
    FixJob,
    GroupStatus,
    JobState,
    Project,
)
from healcode.domain.error_event import ErrorEvent, compute_fingerprint

logger = logging.getLogger(__name__)

SOURCE = "generic"


def hash_ingest_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def new_ingest_key() -> str:
    return secrets.token_urlsafe(32)


class EnqueueError(Exception):
    """Job was committed but could not be enqueued; it has been cancelled."""


class JobConflictError(Exception):
    """Another active job already exists for the group."""


@dataclass
class IngestResult:
    status: Literal["queued", "skipped"]
    reason: str | None = None
    job_id: UUID | None = None


async def _before_group_insert() -> None:
    """Test seam: runs after the group lookup missed and before the insert."""


async def _before_job_insert() -> None:
    """Test seam: runs after the caller's pre-checks and before the job insert."""


async def _upsert_group(
    session: AsyncSession, project: Project, fingerprint: str, title: str, now: datetime
) -> ErrorGroup:
    stmt = select(ErrorGroup).where(
        ErrorGroup.project_id == project.id,
        ErrorGroup.source == SOURCE,
        ErrorGroup.external_id == fingerprint,
    )
    group = (await session.execute(stmt)).scalar_one_or_none()
    if group is None:
        await _before_group_insert()
        group = ErrorGroup(
            project_id=project.id,
            source=SOURCE,
            external_id=fingerprint,
            title=title,
            status=GroupStatus.open,
            event_count=1,
            last_seen=now,
        )
        try:
            # SAVEPOINT: a lost race must not roll back or expire the caller's session.
            async with session.begin_nested():
                session.add(group)
                await session.flush()
            return group
        except IntegrityError:
            logger.info("ingest race on group insert; re-reading existing group")
            group = (await session.execute(stmt)).scalar_one()
    # Atomic increment so concurrent writers do not lose counts.
    # Ordering invariant: this UPDATE takes the group row lock BEFORE the skip checks
    # run, so under READ COMMITTED concurrent ingests for the same group are serialized
    # here and the loser sees the winner's committed job/status when it checks.
    await session.execute(
        update(ErrorGroup)
        .where(ErrorGroup.id == group.id)
        .values(event_count=ErrorGroup.event_count + 1, last_seen=now)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(group)
    return group


async def _skip_reason(
    session: AsyncSession, project: Project, group: ErrorGroup, now: datetime
) -> str | None:
    if group.status in {GroupStatus.pr_open, GroupStatus.branch_pushed}:
        return "in_progress"
    active = (
        await session.execute(
            select(func.count())
            .select_from(FixJob)
            .where(FixJob.group_id == group.id, FixJob.state.in_(ACTIVE_JOB_STATES))
        )
    ).scalar_one()
    if active:
        return "in_progress"
    if group.status == GroupStatus.ignored:
        return "ignored"

    latest = (
        await session.execute(
            select(FixJob)
            .where(FixJob.group_id == group.id)
            .order_by(FixJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if (
        latest is not None
        and latest.state in {JobState.FAILED, JobState.NEEDS_HUMAN}
        and latest.finished_at is not None
        and latest.finished_at > now - timedelta(hours=project.guardrail("cooldown_hours"))
    ):
        return "cooldown"

    recent = (
        await session.execute(
            select(func.count())
            .select_from(FixJob)
            .where(
                FixJob.project_id == project.id,
                FixJob.created_at > now - timedelta(hours=24),
                # R10: jobs cancelled before doing any work (e.g. enqueue failure during a
                # Redis outage, manual cancel) must not burn the daily budget.
                FixJob.state != JobState.CANCELLED,
            )
        )
    ).scalar_one()
    if recent >= project.guardrail("max_jobs_per_day"):
        return "budget"
    return None


async def start_fix_job(
    session: AsyncSession,
    group: ErrorGroup,
    enqueue: Callable[[UUID], Awaitable[None]],
    now: datetime | None = None,
) -> FixJob:
    """Create a QUEUED job, mark the group fixing, commit, then enqueue.

    On enqueue failure the job is cancelled, the group reopened and EnqueueError raised.
    """
    job = FixJob(
        group_id=group.id,
        project_id=group.project_id,
        state=JobState.QUEUED,
        created_at=now or datetime.now(timezone.utc),
    )
    await _before_job_insert()
    try:
        # SAVEPOINT + partial unique index: at most one active job per group.
        async with session.begin_nested():
            session.add(job)
            await session.flush()
    except IntegrityError as exc:
        raise JobConflictError(str(group.id)) from exc
    group.status = GroupStatus.fixing
    await session.commit()
    job_id = job.id
    try:
        await enqueue(job_id)
    except Exception as exc:
        logger.exception("enqueue failed for job %s", job_id)
        job.state = JobState.CANCELLED
        job.failure_reason = f"enqueue failed: {type(exc).__name__}"
        job.finished_at = datetime.now(timezone.utc)
        group.status = GroupStatus.open
        await session.commit()
        raise EnqueueError(str(job_id)) from exc
    return job


async def ingest_event(
    session: AsyncSession,
    project: Project,
    event: ErrorEvent,
    enqueue: Callable[[UUID], Awaitable[None]],
    now: datetime,
) -> IngestResult:
    fingerprint = compute_fingerprint(event)
    title = f"{event.exception_type}: {event.exception_value}"[:200]
    group = await _upsert_group(session, project, fingerprint, title, now)
    session.add(
        ErrorEventRow(
            group_id=group.id,
            release=event.release,
            normalized=event.model_dump(mode="json"),
            received_at=now,
        )
    )

    reason = await _skip_reason(session, project, group, now)
    if reason is not None:
        await session.commit()
        return IngestResult(status="skipped", reason=reason)

    try:
        job = await start_fix_job(session, group, enqueue, now)
    except JobConflictError:
        await session.commit()
        return IngestResult(status="skipped", reason="in_progress")
    return IngestResult(status="queued", job_id=job.id)
