import uuid

from sqlalchemy import select

from healcode.db.models import Project

NEW = {
    "name": "n",
    "repo_full_name": "acme/app",
    "github_installation_id": 7,
    "base_branch": "main",
}


async def test_unauthenticated_requests_401(ctx):
    c = ctx.client
    assert (await c.get("/projects")).status_code == 401
    assert (await c.post("/projects", json=NEW)).status_code == 401
    assert (await c.get(f"/projects/{ctx.pid}/jobs")).status_code == 401
    assert (await c.get(f"/jobs/{uuid.uuid4()}")).status_code == 401
    assert (await c.post(f"/jobs/{uuid.uuid4()}/cancel")).status_code == 401
    assert (await c.get("/health")).status_code == 200


async def test_member_cannot_create_project_403(ctx):
    r = await ctx.client.post("/projects", json=NEW, headers=ctx.member_h)
    assert r.status_code == 403


async def test_admin_create_project_returns_key_once_and_stores_hash(ctx):
    r = await ctx.client.post("/projects", json=NEW, headers=ctx.admin_h)
    assert r.status_code == 201
    data = r.json()
    key = data["ingest_key"]
    assert data["ingest_url"] == f"http://localhost:8000/ingest/generic/{data['id']}"
    assert "ingest_key_hash" not in data
    async with ctx.session_factory() as s:
        p = (await s.execute(select(Project).where(Project.name == "n"))).scalar_one()
        assert p.ingest_key_hash and key not in p.ingest_key_hash
    got = await ctx.client.get(f"/projects/{data['id']}", headers=ctx.member_h)
    assert got.status_code == 200
    assert "ingest_key" not in got.json() and "ingest_key_hash" not in got.json()
    lst = await ctx.client.get("/projects", headers=ctx.member_h)
    assert key not in lst.text and "ingest_key_hash" not in lst.text


async def test_create_project_validation_422(ctx):
    for bad in (
        {"repo_full_name": "no-slash"},
        {"repo_full_name": "a/b/c"},
        {"base_branch": "-x"},
        {"base_branch": "a b"},
        {"base_branch": ""},
        {"mode": "weird"},
        {"path_mappings": [{"from": "a"}]},
        {"guardrails": {"bogus": 1}},
        {"guardrails": {"max_files": 0}},
    ):
        r = await ctx.client.post("/projects", json={**NEW, **bad}, headers=ctx.admin_h)
        assert r.status_code == 422, bad


async def test_rotate_key_invalidates_old_key(ctx):
    body = {"exception": {"type": "E", "value": "v"}, "stacktrace": []}
    url = f"/ingest/generic/{ctx.pid}"
    ok = await ctx.client.post(url, json=body, headers={"Authorization": "Bearer seed-key"})
    assert ok.status_code in (200, 202)
    r = await ctx.client.post(f"/projects/{ctx.pid}/ingest-key/rotate", headers=ctx.member_h)
    assert r.status_code == 403
    r = await ctx.client.post(f"/projects/{ctx.pid}/ingest-key/rotate", headers=ctx.admin_h)
    assert r.status_code == 200
    new_key = r.json()["ingest_key"]
    old = await ctx.client.post(url, json=body, headers={"Authorization": "Bearer seed-key"})
    assert old.status_code == 401
    new = await ctx.client.post(url, json=body, headers={"Authorization": f"Bearer {new_key}"})
    assert new.status_code in (200, 202)


async def test_patch_rejects_invalid_mode_and_guardrails_422(ctx):
    url = f"/projects/{ctx.pid}"
    h = ctx.admin_h
    assert (await ctx.client.patch(url, json={"mode": "nope"}, headers=h)).status_code == 422
    assert (
        await ctx.client.patch(url, json={"guardrails": {"x": 1}}, headers=h)
    ).status_code == 422
    assert (
        await ctx.client.patch(url, json={"guardrails": {"max_files": -1}}, headers=h)
    ).status_code == 422
    assert (
        await ctx.client.patch(url, json={"guardrails": {"max_files": True}}, headers=h)
    ).status_code == 422
    assert (
        await ctx.client.patch(url, json={"mode": "pr"}, headers=ctx.member_h)
    ).status_code == 403
    r = await ctx.client.patch(
        url,
        json={"mode": "branch_only", "guardrails": {"max_files": 3}, "base_branch": "dev"},
        headers=h,
    )
    assert r.status_code == 200
    assert r.json()["mode"] == "branch_only" and r.json()["base_branch"] == "dev"
    assert r.json()["guardrails"] == {"max_files": 3}


async def test_unknown_project_404_and_errors_list(ctx):
    r = await ctx.client.get(f"/projects/{uuid.uuid4()}", headers=ctx.member_h)
    assert r.status_code == 404
    r = await ctx.client.get(f"/projects/{ctx.pid}/errors", headers=ctx.member_h)
    assert r.status_code == 200
    assert [g["id"] for g in r.json()] == [str(ctx.gid)]


async def test_cors_only_public_base_url(ctx):
    r = await ctx.client.get("/health", headers={"Origin": "http://localhost:8000"})
    assert r.headers["access-control-allow-origin"] == "http://localhost:8000"
    assert r.headers["access-control-allow-credentials"] == "true"
    r = await ctx.client.get("/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in r.headers
