import os
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError

from healcode.db.models import (
    ACTIVE_JOB_STATES,
    Base,
    ErrorGroup,
    FixJob,
    JobState,
    Project,
    ProjectMode,
)


def _project() -> Project:
    return Project(
        name="p",
        github_installation_id=1,
        repo_full_name="o/r",
        base_branch="main",
        ingest_key_hash="h",
    )


async def test_error_group_unique_per_project_source_external_id(session):
    project = _project()
    session.add(project)
    await session.flush()
    for _ in range(2):
        session.add(
            ErrorGroup(project_id=project.id, source="sentry", external_id="1", title="t")
        )
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_fix_job_defaults(session):
    project = _project()
    session.add(project)
    await session.flush()
    group = ErrorGroup(project_id=project.id, source="s", external_id="1", title="t")
    session.add(group)
    await session.flush()
    job = FixJob(group_id=group.id, project_id=project.id)
    session.add(job)
    await session.commit()
    await session.refresh(job)
    assert job.state == JobState.QUEUED
    assert job.attempts == 0
    assert isinstance(job.id, uuid.UUID)


async def test_project_defaults_roundtrip(session):
    project = _project()
    session.add(project)
    await session.commit()
    await session.refresh(project)
    assert project.mode == ProjectMode.pr
    assert project.path_mappings == []
    assert project.guardrails == {}


def test_project_guardrail_defaults():
    assert Project(guardrails={}).guardrail("max_attempts") == 3
    assert Project(guardrails={"max_attempts": 5}).guardrail("max_attempts") == 5
    assert Project(guardrails=None).guardrail("max_jobs_per_day") == 10
    assert Project(guardrails={}).guardrail("cooldown_hours") == 24
    assert Project(guardrails={}).guardrail("max_files") == 10
    assert Project(guardrails={}).guardrail("max_diff_lines") == 200


def test_project_guardrail_unknown_raises():
    with pytest.raises(KeyError):
        Project(guardrails={}).guardrail("nope")


def test_active_job_states():
    assert ACTIVE_JOB_STATES == {
        JobState.QUEUED,
        JobState.PREPARING,
        JobState.ANALYZING,
        JobState.PATCHING,
        JobState.PUSHING,
    }


def test_migration_matches_models(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path}/mig.db"
    monkeypatch.setenv("DATABASE_URL", url)
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    cfg = Config(os.path.join(root, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(root, "migrations"))
    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{tmp_path}/mig.db")
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(ctx, Base.metadata)
    engine.dispose()
    assert diff == []


async def _seed_job(session_factory, created_at):
    async with session_factory() as s:
        project = _project()
        s.add(project)
        await s.flush()
        group = ErrorGroup(project_id=project.id, source="s", external_id="1", title="t")
        s.add(group)
        await s.flush()
        job = FixJob(group_id=group.id, project_id=project.id, created_at=created_at)
        s.add(job)
        await s.commit()
        return job.id


async def test_datetime_roundtrip_is_tz_aware(session_factory):
    job_id = await _seed_job(session_factory, datetime.now(timezone.utc))
    async with session_factory() as fresh:
        job = await fresh.get(FixJob, job_id)
        assert job.created_at.tzinfo is not None
        assert job.created_at.utcoffset() == timedelta(0)


async def test_sql_side_datetime_comparison(session_factory):
    now = datetime.now(timezone.utc)
    await _seed_job(session_factory, now - timedelta(hours=1))
    await _seed_job(session_factory, now - timedelta(hours=48))
    async with session_factory() as s:
        rows = (
            await s.scalars(select(FixJob).where(FixJob.created_at >= now - timedelta(hours=24)))
        ).all()
    assert len(rows) == 1


async def test_naive_datetime_rejected(session_factory):
    with pytest.raises(Exception, match="naive datetime"):
        await _seed_job(session_factory, datetime.now())
