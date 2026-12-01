import httpx
import pytest_asyncio

from healcode.api.app import create_app
from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import issue_session_token
from healcode.db.models import Project, Role, User
from healcode.ingest.service import hash_ingest_key
from healcode.web.csrf import csrf_token_for


class Ctx:
    pass


@pytest_asyncio.fixture
async def ctx(session_factory, settings):
    c = Ctx()
    c.settings = settings

    async def enqueue(job_id):
        return None

    app = create_app(settings, session_factory=session_factory, enqueue=enqueue)
    async with session_factory() as s:
        admin = User(github_user_id=1, login="admin", role=Role.admin)
        member = User(github_user_id=2, login="mem", role=Role.member)
        project = Project(
            name="p",
            github_installation_id=1,
            repo_full_name="o/r",
            base_branch="main",
            ingest_key_hash=hash_ingest_key("seed-key"),
        )
        s.add_all([admin, member, project])
        await s.commit()
        c.pid = project.id
        c.admin_session = issue_session_token(admin.id, settings)
        c.member_session = issue_session_token(member.id, settings)
    c.admin_csrf = csrf_token_for(c.admin_session, settings)
    c.member_csrf = csrf_token_for(c.member_session, settings)
    c.cookie = SESSION_COOKIE
    c.app = app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        c.client = client
        yield c
