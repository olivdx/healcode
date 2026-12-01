from datetime import datetime, timezone

import httpx
import pytest_asyncio

from healcode.api.app import create_app
from healcode.auth.tokens import issue_session_token
from healcode.db.models import (
    ErrorGroup,
    FixJob,
    GroupStatus,
    Project,
    Role,
    User,
)
from healcode.ingest.service import hash_ingest_key

KEY = "seed-key"


class Ctx:
    pass


@pytest_asyncio.fixture
async def ctx(session_factory, settings):
    c = Ctx()
    c.enqueued = []
    c.fail_enqueue = False

    async def enqueue(job_id):
        if c.fail_enqueue:
            raise RuntimeError("queue down")
        c.enqueued.append(job_id)

    c.session_factory = session_factory
    c.settings = settings
    app = create_app(settings, session_factory=session_factory, enqueue=enqueue)
    async with session_factory() as s:
        admin = User(github_user_id=1, login="admin", role=Role.admin)
        member = User(github_user_id=2, login="mem", role=Role.member)
        project = Project(
            name="p",
            github_installation_id=1,
            repo_full_name="o/r",
            base_branch="main",
            ingest_key_hash=hash_ingest_key(KEY),
        )
        other = Project(
            name="q",
            github_installation_id=1,
            repo_full_name="o/q",
            base_branch="main",
            ingest_key_hash=hash_ingest_key("k2"),
        )
        s.add_all([admin, member, project, other])
        await s.flush()
        group = ErrorGroup(
            project_id=project.id,
            source="generic",
            external_id="fp1",
            title="boom",
            status=GroupStatus.open,
            event_count=1,
        )
        s.add(group)
        await s.commit()
        c.pid, c.other_pid, c.gid = project.id, other.id, group.id
        c.admin_h = {"Authorization": "Bearer " + issue_session_token(admin.id, settings)}
        c.member_h = {"Authorization": "Bearer " + issue_session_token(member.id, settings)}

    async def make_job(state, group_id=None, created_at=None, **kw):
        async with session_factory() as s:
            j = FixJob(
                group_id=group_id or c.gid,
                project_id=c.pid,
                state=state,
                created_at=created_at or datetime.now(timezone.utc),
                **kw,
            )
            s.add(j)
            await s.commit()
            return j.id

    c.make_job = make_job
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        c.client = client
        c.app = app
        yield c
