import pytest_asyncio
import pytest

from healcode.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        jwt_secret="test-secret-" + "x" * 32,
        database_url="sqlite+aiosqlite:///:memory:",
        github_app_id=1,
        github_app_private_key="test-pem",
        github_oauth_client_id="test-client-id",
        github_oauth_client_secret="test-client-secret",
        allowed_github_org="test-org",
        admin_github_logins=["admin"],
        llm_model="anthropic:claude-sonnet-4-5",
        public_base_url="http://localhost:8000",
    )


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    from healcode.db.models import Base
    from healcode.db.session import make_engine, make_session_factory

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield make_session_factory(engine)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session(session_factory):
    async with session_factory() as s:
        yield s
