"""Setup -> install -> login -> wizard -> ingest -> PR, driven through the real HTTP routes."""

import html
import json
import re
import subprocess
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone

import httpx
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from healcode.api.app import create_app
from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import issue_session_token
from healcode.db.models import Role, User
from healcode.github_app.provider import ConfiguredGitHubProvider
from healcode.web.csrf import csrf_token_for
from healcode.worker.job import InMemoryLocker, WorkerDeps, run_fix_job

FIX = json.dumps(
    {
        "root_cause": "division by zero in total()",
        "summary": "divide by the number of items",
        "edits": [
            {
                "path": "app.py",
                "search": "    return sum(xs) / 0",
                "replace": "    return sum(xs) / max(len(xs), 1)",
            }
        ],
    }
)
API = "https://api.github.com"
SETUP_TOKEN = "s" * 40
INSTALLATION_ID = 42


def _git_show(bare, ref):
    return subprocess.run(
        ["git", "--git-dir", str(bare), "show", ref],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout


def _pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


async def test_setup_to_pr_via_ui(
    settings, session_factory, remote_repo, remote_repo_path, tmp_path, fake_llm_cls
):
    unconfigured = settings.model_copy(
        update={
            "github_app_id": None,
            "github_app_private_key": None,
            "github_oauth_client_id": None,
            "github_oauth_client_secret": None,
            "setup_token": SETUP_TOKEN,
        }
    )

    class LocalCloneProvider(ConfiguredGitHubProvider):
        # Only the clone target is local; token minting and PR opening run the real code.
        def clone_url(self, repo_full_name: str) -> str:
            return remote_repo

    worker_http = httpx.AsyncClient()
    deps = WorkerDeps(
        session_factory=session_factory,
        provider=LocalCloneProvider(session_factory, unconfigured, worker_http),
        llm=fake_llm_cls([FIX]),
        locker=InMemoryLocker(),
        workspace_root=tmp_path / "ws",
    )

    async def inline(job_id):
        await run_fix_job(job_id, deps)

    app = create_app(unconfigured, session_factory=session_factory, enqueue=inline)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        with respx.mock(assert_all_called=False) as gh:
            gh.post(f"{API}/app-manifests/abc/conversions").respond(
                201,
                json={
                    "id": 777,
                    "slug": "healcode-test-org",
                    "owner": {"login": "test-org"},
                    "client_id": "Iv1.abc",
                    "client_secret": "CLIENT-SECRET-VALUE",
                    "pem": _pem(),
                    "webhook_secret": "WEBHOOK-SECRET-VALUE",
                },
            )
            gh.get(f"{API}/app/installations/{INSTALLATION_ID}").respond(
                200,
                json={
                    "id": INSTALLATION_ID,
                    "account": {"login": "test-org", "type": "Organization"},
                    "suspended_at": None,
                },
            )
            gh.post(f"{API}/app/installations/{INSTALLATION_ID}/access_tokens").respond(
                201, json={"token": "ghs_FAKE_INSTALLATION_TOKEN", "expires_at": expires}
            )
            gh.get(url__startswith=f"{API}/installation/repositories").respond(
                200, json={"repositories": [{"full_name": "test-org/demo"}]}
            )
            gh.get(url__startswith=f"{API}/repos/test-org/demo/branches").respond(
                200, json=[{"name": "main"}]
            )
            pulls = gh.post(f"{API}/repos/test-org/demo/pulls").respond(
                201,
                json={"number": 7, "html_url": "https://github.com/test-org/demo/pull/7"},
            )
            labels = gh.post(f"{API}/repos/test-org/demo/issues/7/labels").respond(200, json=[])

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                # 1. setup token -> manifest page -> callback -> install -> verified
                r = await client.post("/setup/token", data={"token": SETUP_TOKEN})
                assert r.status_code == 303
                assert (await client.get("/setup")).status_code == 200
                state = client.cookies.get("hc_setup_state")
                r = await client.get("/setup/github/callback", params={"code": "abc", "state": state})
                assert r.status_code == 303
                assert r.headers["location"] == (
                    "https://github.com/apps/healcode-test-org/installations/new"
                )
                r = await client.get("/github/installed", params={"installation_id": INSTALLATION_ID})
                assert r.status_code == 200
                assert (await client.get("/setup")).status_code == 404  # setup closed

                # 2. admin session
                async with session_factory() as s:
                    admin = User(github_user_id=1, login="admin", role=Role.admin)
                    s.add(admin)
                    await s.commit()
                    session_token = issue_session_token(admin.id, unconfigured)
                client.cookies.set(SESSION_COOKIE, session_token)
                csrf = csrf_token_for(session_token, unconfigured)

                # 3. wizard
                r = await client.get("/app/projects/new")
                assert r.status_code == 200
                r = await client.post(
                    "/app/projects",
                    data={
                        "installation_id": str(INSTALLATION_ID),
                        "repo": "test-org/demo",
                        "base_branch": "main",
                        "name": "demo",
                        "csrf_token": csrf,
                    },
                )
                assert r.status_code == 200, r.text
                page = html.unescape(r.text)
                ingest_url = re.search(r"http://[^\s<\"']*/ingest/generic/[0-9a-f-]+", page)
                key = re.search(r"Ingest key</dt><dd><code>([A-Za-z0-9_-]+)</code>", page)
                assert ingest_url and key, page

                # 4. ingest -> inline worker -> job page
                r = await client.post(
                    urlparse(ingest_url.group(0)).path,
                    json={
                        "exception": {"type": "ZeroDivisionError", "value": "division by zero"},
                        "stacktrace": [{"filename": "app.py", "lineno": 2, "function": "total"}],
                    },
                    headers={"Authorization": f"Bearer {key.group(1)}"},
                )
                assert r.status_code == 202, r.text
                job_id = r.json()["job_id"]
                r = await client.get(f"/app/jobs/{job_id}")
                assert r.status_code == 200
                assert "PR_OPENED" in r.text
                assert "https://github.com/test-org/demo/pull/7" in r.text
                assert "ghs_FAKE_INSTALLATION_TOKEN" not in r.text

    finally:
        await worker_http.aclose()
    branch = re.search(r"healcode/[A-Za-z0-9._/-]+", r.text).group(0)
    assert "max(len(xs), 1)" in _git_show(remote_repo_path, f"{branch}:app.py")
    assert "/ 0" in _git_show(remote_repo_path, "main:app.py")
    assert pulls.call_count == 1 and labels.call_count == 1
    body = json.loads(pulls.calls[0].request.content)
    assert body["draft"] is True and body["head"] == branch and body["base"] == "main"
    assert json.loads(labels.calls[0].request.content) == {"labels": ["healcode:unverified"]}
