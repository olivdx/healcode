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


_TEST_GIT_ENV_ARGS = [
    "-c", "user.name=seed", "-c", "user.email=seed@example.com",
    "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
]


@pytest.fixture
def remote_repo_path(tmp_path):
    """Bare repo with branch `main` (app.py with a bug, web/index.ts)."""
    import subprocess

    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"

    def git(*args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=60)

    git("init", "--bare", "-b", "main", str(bare))
    git("init", "-b", "main", str(seed))
    (seed / "web").mkdir()
    (seed / "app.py").write_text("def total(xs):\n    return sum(xs) / 0\n", newline="\n")
    (seed / "web" / "index.ts").write_text("export const x = 1;\n", newline="\n")
    git(*_TEST_GIT_ENV_ARGS, "add", "-A", cwd=seed)
    git(*_TEST_GIT_ENV_ARGS, "commit", "-m", "seed", cwd=seed)
    git("push", bare.as_uri(), "main:refs/heads/main", cwd=seed)
    return bare


@pytest.fixture
def remote_repo(remote_repo_path) -> str:
    """file:// URL of the seeded bare repo (see `remote_repo_path` for its Path)."""
    return remote_repo_path.as_uri()
