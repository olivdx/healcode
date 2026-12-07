import asyncio
import json
import os
import stat
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from evaluation.fake import load_script
from evaluation.prepare import prepare_case
from evaluation.report import render_report
from evaluation.runner import (
    RunOptions, _clear_readonly_and_retry, _cost, discover_cases, dry_run_text, plan_runs,
    run_experiment, run_one,
)
from evaluation.sandbox import TestOutput as SandboxOutput
from evaluation.score import diff_stats, ground_truth_match, score_patch


ROOT = Path(__file__).resolve().parents[2] / "evaluation"
FIXTURE = ROOT / "fixtures" / "zero_division"


def test_workspace_cleanup_retries_readonly_file_after_permission_error(tmp_path):
    path = tmp_path / "readonly-git-object"
    path.write_bytes(b"object")
    path.chmod(stat.S_IREAD)
    calls = []

    def remove(name):
        calls.append(name)
        if not path.stat().st_mode & stat.S_IWUSR:
            raise PermissionError("simulated Windows read-only object")
        path.unlink()

    try:
        with pytest.raises(PermissionError) as error:
            remove(str(path))
        _clear_readonly_and_retry(remove, str(path),
                                  (PermissionError, error.value, None))
        assert not path.exists() and len(calls) == 2
    finally:
        if path.exists():
            path.chmod(stat.S_IWRITE | stat.S_IREAD)


def test_plan_is_interleaved_and_dry_run_estimates_without_execution():
    cases = discover_cases([ROOT / "fixtures" / "zero_division",
                            ROOT / "fixtures" / "key_error"])
    options = RunOptions(repeats=2, seed=7, price_in=1, price_out=2)
    plan = plan_runs(cases, options)
    assert [item.index for item in plan] == list(range(1, 13))
    assert [item.config for item in plan[:3]] == ["window", "function", "function+usage"]
    assert [item.case.id for item in plan[:6]] == [plan[0].case.id] * 3 + [plan[3].case.id] * 3
    assert [item.case.id for item in plan[:6]] == [item.case.id for item in plan[6:]]
    summary = dry_run_text(plan, options)
    assert "patch_attempts_upper_bound=36" in summary
    assert "llm_calls_upper_bound=180" in summary
    assert "estimated_cost_usd=" in summary


@pytest.mark.asyncio
async def test_dry_run_never_opens_output_or_calls_runner(tmp_path, monkeypatch, capsys):
    import evaluation.runner as module

    async def forbidden(*args, **kwargs):
        raise AssertionError("dry run executed a case")

    monkeypatch.setattr(module, "run_one", forbidden)
    output = tmp_path / "results.jsonl"
    cases = discover_cases([FIXTURE])
    assert await run_experiment(cases, RunOptions(dry_run=True), output) == (0, None)
    assert not output.exists()
    assert "planned_runs=9" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_resume_keeps_existing_bytes_and_max_runs(tmp_path, monkeypatch):
    import evaluation.runner as module

    async def fake_run(item, options, version, script):
        row = module._new_row(item, options, version)
        row["outcome"] = "passed"
        row["estimated_cost_usd"] = 0.01
        return row

    monkeypatch.setattr(module, "run_one", fake_run)
    monkeypatch.setattr(module, "_version", lambda: "fixed")
    cases = discover_cases([FIXTURE])
    output = tmp_path / "results.jsonl"
    options = RunOptions(repeats=1, llm="fake:unused", max_runs=1)
    monkeypatch.setattr(module, "load_script", lambda path: {"cases": {}})
    assert await run_experiment(cases, options, output) == (1, "max-runs reached")
    first = output.read_bytes()
    assert await run_experiment(cases, replace(options, resume=True, max_runs=None), output) == (2, None)
    assert output.read_bytes().startswith(first)
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert len(rows) == 3 and len({row["run_id"] for row in rows}) == 3
    assert await run_experiment(cases, replace(options, resume=True, max_runs=None), output) == (0, None)
    assert output.read_bytes().startswith(first)


@pytest.mark.asyncio
async def test_circuit_breaker_and_cost_cap_leave_resumable_rows(tmp_path, monkeypatch):
    import evaluation.runner as module

    async def failure(item, options, version, script):
        row = module._new_row(item, options, version)
        row["outcome"] = "harness_error"
        row["estimated_cost_usd"] = 0.02
        return row

    monkeypatch.setattr(module, "run_one", failure)
    monkeypatch.setattr(module, "load_script", lambda path: {"cases": {}})
    monkeypatch.setattr(module, "_version", lambda: "fixed")
    cases = discover_cases([FIXTURE])
    output = tmp_path / "circuit.jsonl"
    opts = RunOptions(repeats=1, llm="fake:unused", max_consecutive_failures=2)
    written, reason = await run_experiment(cases, opts, output)
    assert written == 2 and "circuit breaker" in reason
    assert len(output.read_text().splitlines()) == 2
    resumed_count, resumed_reason = await run_experiment(cases, replace(opts, resume=True), output)
    assert resumed_count == 0 and "circuit breaker already open" in resumed_reason
    capped = tmp_path / "cost.jsonl"
    cost_opts = replace(opts, max_consecutive_failures=5, max_cost_usd=0.02,
                        price_in=1, price_out=1)
    assert await run_experiment(cases, cost_opts, capped) == (1, "max-cost-usd reached")


def _xml(*, failure=False):
    return '<testsuite><testcase classname="tests.test_app" name="test_bug">' + (
        '<failure message="bad">bad</failure>' if failure else '') + '</testcase></testsuite>'


@pytest.mark.parametrize("responses,outcome", [
    ([SandboxOutput(0, "", "", False, _xml()), SandboxOutput(0, "", "", False, _xml())], "passed"),
    ([SandboxOutput(1, "", "", False, _xml(failure=True))], "tests_failed"),
    ([SandboxOutput(0, "", "", False, _xml()), SandboxOutput(1, "", "", False, _xml(failure=True))], "regression"),
    ([SandboxOutput(None, "", "", True, None)], "sandbox_timeout"),
])
def test_sandbox_scoring_outcomes(responses, outcome, tmp_path):
    class Runner:
        def __init__(self):
            self.responses = iter(responses)

        def run(self, *args, **kwargs):
            return next(self.responses)

    case = discover_cases([FIXTURE])[0]
    actual, counts, elapsed = score_patch(case, Runner(), tmp_path)
    assert actual == outcome
    assert elapsed >= 0
    assert counts["target_failed"] == (1 if outcome == "tests_failed" else 0)


@pytest.mark.skipif(os.name != "posix", reason="local sandbox requires POSIX")
@pytest.mark.asyncio
async def test_fake_run_stores_diff_by_default_and_can_omit_it(tmp_path):
    case = discover_cases([FIXTURE])[0]
    prepare_case(case, build_image=False)
    script = load_script(ROOT / "scripts" / "demo.json")
    item = plan_runs([case], RunOptions(repeats=1))[2]  # function+usage: normal fix
    options = RunOptions(repeats=1, llm=f"fake:{ROOT / 'scripts' / 'demo.json'}",
                         sandbox="local", trusted=True)
    with pytest.warns(RuntimeWarning):
        row = await run_one(item, options, "fixed", script)
    assert row["outcome"] == "passed"
    assert row["patch_diff"].startswith("diff --git")
    assert row["attempts_recorded"] == 1 and row["llm_calls"] == 1
    assert row["attempts"][0]["tokens_in"] == 100
    assert "prompt" not in json.dumps(row).lower()
    with pytest.warns(RuntimeWarning):
        private = await run_one(item, replace(options, no_store_diffs=True), "fixed", script)
    assert private["outcome"] == "passed" and "patch_diff" not in private
    with pytest.warns(RuntimeWarning):
        kept = await run_one(item, replace(options, keep_workdir=True), "fixed", script)
    workdir = Path(kept["workdir"])
    try:
        assert (workdir / "worktrees").is_dir()
        assert any((path / "mathops.py").is_file() for path in (workdir / "worktrees").iterdir())
    finally:
        import shutil

        shutil.rmtree(workdir)


def test_missing_usage_makes_cost_unknown_and_diff_stats_are_stable():
    opts = RunOptions(price_in=1, price_out=2)
    assert _cost([{"tokens_in": 10, "tokens_out": None}], opts) is None
    assert _cost([{"tokens_in": 10, "tokens_out": 5}], opts) == 0.00002
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n-old\n+new\n"
    assert diff_stats(diff) == {"files": 1, "lines_added": 1, "lines_removed": 1}
    assert ground_truth_match(discover_cases([FIXTURE])[0], diff) is False
    truth = (FIXTURE / "fix.diff").read_text()
    assert ground_truth_match(discover_cases([FIXTURE])[0], truth) is True


def _golden_rows():
    rows = []
    for case, config, outcome in [
        ("alpha", "window", "passed"), ("beta", "window", "tests_failed"),
        ("alpha", "function", "passed"), ("beta", "function", "passed"),
        ("alpha", "function+usage", "passed"), ("beta", "function+usage", "tests_failed"),
    ]:
        rows.append({
            "case_id": case, "config": config, "outcome": outcome,
            "first_attempt_pass": outcome == "passed", "attempts_recorded": 1,
            "attempts": [{"tokens_in": 10, "tokens_out": 5, "tokens_reasoning": 0,
                          "latency_ms": 20}],
            "estimated_cost_usd": 0.1, "tags": ["tiny"],
            "contamination_risk": "low",
            "started_at": "ignored", "run_id": "ignored",
        })
    return rows


def test_report_golden_and_timestamp_independence():
    rows = _golden_rows()
    report, csv_text = render_report(rows, seed=7)
    golden = (Path(__file__).parent / "golden_report.md").read_text(encoding="utf-8")
    assert report == golden
    rows[0]["started_at"] = "different"
    assert render_report(rows, seed=7) == (report, csv_text)
    assert "SMALL SAMPLE" in report and "includes 0" in report
