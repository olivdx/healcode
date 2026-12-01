import uuid

import httpx
import pytest_asyncio
from fastapi import FastAPI

from healcode.db.models import Project
from healcode.ingest.routes import router
from healcode.ingest.service import hash_ingest_key

KEY = "secret-key"
BODY = {
    "exception": {"type": "ValueError", "value": "boom"},
    "stacktrace": [{"filename": "app/a.py", "lineno": 3, "function": "f"}],
}


class _Enqueued(list):
    fail = False


@pytest_asyncio.fixture
async def ctx(session_factory):
    enqueued = _Enqueued()

    async def enqueue(job_id):
        if enqueued.fail:
            raise RuntimeError("queue down")
        enqueued.append(job_id)

    app = FastAPI()
    app.include_router(router)
    app.state.session_factory = session_factory
    app.state.enqueue = enqueue
    async with session_factory() as s:
        p = Project(
            name="p",
            github_installation_id=1,
            repo_full_name="o/r",
            base_branch="main",
            ingest_key_hash=hash_ingest_key(KEY),
        )
        s.add(p)
        await s.commit()
        pid = p.id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client, pid, enqueued


def auth(key=KEY):
    return {"Authorization": f"Bearer {key}"}


async def test_ingest_unknown_project_404(ctx):
    client, _, _ = ctx
    r = await client.post(f"/ingest/generic/{uuid.uuid4()}", json=BODY, headers=auth())
    assert r.status_code == 404


async def test_ingest_wrong_key_401(ctx):
    client, pid, _ = ctx
    r = await client.post(f"/ingest/generic/{pid}", json=BODY, headers=auth("nope"))
    assert r.status_code == 401
    r = await client.post(f"/ingest/generic/{pid}", json=BODY)
    assert r.status_code == 401


async def test_ingest_valid_returns_202_with_job_id(ctx):
    client, pid, enqueued = ctx
    r = await client.post(f"/ingest/generic/{pid}", json=BODY, headers=auth())
    assert r.status_code == 202
    data = r.json()
    assert data["status"] == "queued" and data["job_id"]
    assert [str(j) for j in enqueued] == [data["job_id"]]
    r = await client.post(f"/ingest/generic/{pid}", json=BODY, headers=auth())
    assert r.status_code == 200
    assert r.json() == {"status": "skipped", "reason": "in_progress"}


async def test_ingest_rejects_oversized_payload(ctx):
    client, pid, _ = ctx
    big = {**BODY, "raw": "x" * 300_000}
    r = await client.post(f"/ingest/generic/{pid}", json=big, headers=auth())
    assert r.status_code == 413


async def test_ingest_rejects_oversized_body_without_content_length(ctx):
    client, pid, _ = ctx

    async def chunks():
        for _ in range(3):
            yield b" " * 100_000

    r = await client.post(
        f"/ingest/generic/{pid}",
        content=chunks(),
        headers={**auth(), "Content-Type": "application/json"},
    )
    assert r.status_code == 413


async def test_ingest_invalid_payload_422(ctx):
    client, pid, _ = ctx
    r = await client.post(f"/ingest/generic/{pid}", json={"foo": 1}, headers=auth())
    assert r.status_code == 422
    r = await client.post(
        f"/ingest/generic/{pid}",
        content=b"not json",
        headers={**auth(), "Content-Type": "application/json"},
    )
    assert r.status_code == 422


async def test_ingest_deeply_nested_json_422(ctx):
    client, pid, _ = ctx
    r = await client.post(
        f"/ingest/generic/{pid}",
        content=b"[" * 200_000,
        headers={**auth(), "Content-Type": "application/json"},
    )
    assert r.status_code == 422


async def test_enqueue_failure_returns_503_and_recovers(ctx, session_factory):
    from sqlalchemy import select

    from healcode.db.models import ErrorGroup, FixJob, GroupStatus, JobState

    client, pid, enqueued = ctx
    enqueued.fail = True
    r = await client.post(f"/ingest/generic/{pid}", json=BODY, headers=auth())
    assert r.status_code == 503
    assert r.json() == {"status": "error", "reason": "enqueue_failed"}
    async with session_factory() as s:
        job = (await s.execute(select(FixJob))).scalar_one()
        group = (await s.execute(select(ErrorGroup))).scalar_one()
        assert job.state == JobState.CANCELLED
        assert job.failure_reason == "enqueue failed: RuntimeError"
        assert group.status == GroupStatus.open
    enqueued.fail = False
    r = await client.post(f"/ingest/generic/{pid}", json=BODY, headers=auth())
    assert r.status_code == 202


async def test_ingest_overlong_release_or_exception_type_is_422(ctx):
    client, pid, enqueued = ctx
    for extra in ({"release": "r" * 256}, {"exception": {"type": "E" * 256, "value": "v"}}):
        r = await client.post(f"/ingest/generic/{pid}", json={**BODY, **extra}, headers=auth())
        assert r.status_code == 422
    assert enqueued == []


async def test_ingest_overlong_fingerprint_is_accepted(ctx, session_factory):
    from sqlalchemy import select

    from healcode.db.models import ErrorGroup

    client, pid, _ = ctx
    r = await client.post(
        f"/ingest/generic/{pid}",
        json={**BODY, "fingerprint": "x y~" * 100},
        headers=auth(),
    )
    assert r.status_code == 202
    async with session_factory() as s:
        group = (await s.execute(select(ErrorGroup))).scalar_one()
        assert len(group.external_id) == 32
