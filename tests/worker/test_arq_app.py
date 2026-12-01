import uuid

import pytest
from arq import Retry

from healcode.db.models import JobState
from healcode.worker import arq_app
from healcode.worker.job import Deferred


async def test_fix_job_returns_final_state_value(monkeypatch):
    seen = {}

    async def fake_run(job_id, deps):
        seen["args"] = (job_id, deps)
        return JobState.PR_OPENED

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    jid = uuid.uuid4()
    out = await arq_app.fix_job({"deps": "D"}, str(jid))
    assert out == JobState.PR_OPENED.value
    assert seen["args"] == (jid, "D")


async def test_fix_job_turns_deferred_into_retry(monkeypatch):
    async def fake_run(job_id, deps):
        raise Deferred("project:x")

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    with pytest.raises(Retry) as ei:
        await arq_app.fix_job({"deps": None}, str(uuid.uuid4()))
    assert ei.value.defer_score == 30 * 1000


async def test_enqueue_fix_job_uses_stable_job_id_and_tolerates_duplicates(monkeypatch):
    calls = []

    class Pool:
        async def enqueue_job(self, name, *args, **kw):
            calls.append((name, args, kw))
            return None  # arq: duplicate job id

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(arq_app, "_get_pool", fake_pool)
    jid = uuid.uuid4()
    await arq_app.enqueue_fix_job(jid)
    assert calls == [("fix_job", (str(jid),), {"_job_id": f"fix:{jid}"})]


def test_worker_settings_limits():
    ws = arq_app.WorkerSettings
    assert ws.functions == [arq_app.fix_job]
    assert (ws.max_jobs, ws.job_timeout, ws.max_tries) == (4, 1800, 20)
