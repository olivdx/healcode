import json
import subprocess

import httpx

from healcode.api.app import create_app
from healcode.auth.tokens import issue_session_token
from healcode.db.models import Role, User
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


def _git_show(bare, ref):
    return subprocess.run(
        ["git", "--git-dir", str(bare), "show", ref],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout


async def test_ingest_to_draft_pr_end_to_end(
    settings, session_factory, remote_repo, remote_repo_path, tmp_path,
    fake_git_provider_cls, fake_llm_cls,
):
    provider = fake_git_provider_cls(remote_repo)
    deps = WorkerDeps(
        session_factory=session_factory,
        provider=provider,
        llm=fake_llm_cls([FIX]),
        locker=InMemoryLocker(),
        workspace_root=tmp_path / "ws",
    )

    async def inline(job_id):
        await run_fix_job(job_id, deps)

    app = create_app(settings, session_factory=session_factory, enqueue=inline)
    async with session_factory() as s:
        admin = User(github_user_id=1, login="admin", role=Role.admin)
        s.add(admin)
        await s.commit()
        token = issue_session_token(admin.id, settings)
    admin_h = {"Authorization": f"Bearer {token}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post(
            "/projects",
            json={
                "name": "demo",
                "repo_full_name": "acme/demo",
                "github_installation_id": 42,
                "base_branch": "main",
            },
            headers=admin_h,
        )
        assert r.status_code == 201, r.text
        project = r.json()
        r = await client.post(
            f"/ingest/generic/{project['id']}",
            json={
                "exception": {"type": "ZeroDivisionError", "value": "division by zero"},
                "stacktrace": [{"filename": "app.py", "lineno": 2, "function": "total"}],
            },
            headers={"Authorization": f"Bearer {project['ingest_key']}"},
        )
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]
        r = await client.get(f"/jobs/{job_id}", headers=admin_h)
        assert r.status_code == 200
        job = r.json()

    assert job["state"] == "PR_OPENED", job
    branch = job["branch"]
    assert branch.startswith("healcode/")
    assert "max(len(xs), 1)" in _git_show(remote_repo_path, f"{branch}:app.py")
    assert "/ 0" in _git_show(remote_repo_path, "main:app.py")
    assert len(provider.prs) == 1
    pr = provider.prs[0]
    assert pr["labels"] == ["healcode:unverified"]
    assert pr["head"] == branch and pr["base"] == "main"
