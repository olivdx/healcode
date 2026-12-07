"""Interleaved, resumable offline experiments over prepared cases."""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from uuid import NAMESPACE_URL, uuid4, uuid5

from emend.domain.error_event import ErrorEvent
from emend.fixer.llm import LangChainLLM
from emend.gitops.workspace import GitWorkspace

from evaluation.configurations import CONFIGURATIONS, configuration
from evaluation.fake import ScriptedLLM, load_script, responses_for
from evaluation.loop import LoopOptions, run_patch_loop, select_frames
from evaluation.prepare import load_prepared
from evaluation.sandbox import SandboxRunner
from evaluation.schema import Case, CaseError, load_case
from evaluation.score import diff_stats, ground_truth_match, score_patch


OUTCOMES = frozenset({
    "passed", "tests_failed", "regression", "guardrail_rejected",
    "invalid_proposal", "syntax_error", "edit_failed", "llm_empty",
    "llm_unavailable", "llm_timeout", "no_context", "sandbox_timeout",
    "harness_error",
})
_CIRCUIT_OUTCOMES = frozenset({"llm_unavailable", "llm_timeout", "harness_error"})


@dataclass(frozen=True)
class RunOptions:
    repeats: int = 3
    workers: int = 1
    configs: tuple[str, ...] = ("window", "function", "function+usage")
    seed: int = 0
    llm: str | None = None
    sandbox: str = "docker"
    trusted: bool = False
    max_runs: int | None = None
    max_cost_usd: float | None = None
    price_in: float | None = None
    price_out: float | None = None
    max_consecutive_failures: int = 5
    timeout_s: float = 120
    max_output_tokens: int = 4096
    llm_timeout_s: float = 300
    no_store_diffs: bool = False
    keep_workdir: bool = False
    dry_run: bool = False
    resume: bool = False
    loop: LoopOptions = LoopOptions()


@dataclass(frozen=True)
class PlannedRun:
    index: int
    case: Case
    config: str
    repeat: int


def discover_cases(paths: Iterable[Path]) -> list[Case]:
    found: list[Case] = []
    for path in paths:
        path = Path(path)
        if (path / "case.json").is_file():
            found.append(load_case(path))
        elif path.is_dir():
            found.extend(load_case(child) for child in sorted(path.iterdir())
                         if (child / "case.json").is_file())
        else:
            raise CaseError(f"case path does not exist: {path}")
    ids = [case.id for case in found]
    if not found or len(ids) != len(set(ids)):
        raise CaseError("cases must be nonempty with unique ids")
    return found


def plan_runs(cases: list[Case], options: RunOptions) -> list[PlannedRun]:
    if options.repeats < 1 or options.workers < 1:
        raise ValueError("repeats and workers must be positive")
    if options.workers != 1:
        raise ValueError("B2 currently supports --workers 1 only to preserve ordered circuit breakers")
    if not options.configs or any(name not in CONFIGURATIONS for name in options.configs):
        raise ValueError("unknown or empty configuration list")
    if options.loop.max_attempts < 1 or options.loop.max_deferrals < 1:
        raise ValueError("max attempts and max deferrals must be positive")
    if (options.loop.max_files < 1 or options.loop.max_diff_lines < 1
            or options.loop.max_context_chars < 1 or options.max_output_tokens < 1
            or options.llm_timeout_s <= 0 or options.timeout_s <= 0):
        raise ValueError("guardrails, budgets and timeouts must be positive")
    if options.max_consecutive_failures < 1:
        raise ValueError("max consecutive failures must be positive")
    if options.max_runs is not None and options.max_runs < 0:
        raise ValueError("max runs must be nonnegative")
    for value in (options.price_in, options.price_out, options.max_cost_usd):
        if value is not None and value < 0:
            raise ValueError("prices and cost caps must be nonnegative")
    shuffled = list(cases)
    random.Random(options.seed).shuffle(shuffled)
    return [
        PlannedRun(1 + (repeat - 1) * len(shuffled) * len(options.configs)
                   + case_index * len(options.configs) + config_index,
                   case, name, repeat)
        for repeat in range(1, options.repeats + 1)
        for case_index, case in enumerate(shuffled)
        for config_index, name in enumerate(options.configs)
    ]


def dry_run_text(plan: list[PlannedRun], options: RunOptions) -> str:
    lines = [f"{item.index}: {item.case.id} {item.config} repeat={item.repeat}" for item in plan]
    patch_attempts = len(plan) * options.loop.max_attempts
    # Deferrals do not consume attempts, so the true cap includes the maximum
    # transient calls that can precede each recorded attempt.
    upper = patch_attempts * options.loop.max_deferrals
    lines.append(f"planned_runs={len(plan)} patch_attempts_upper_bound={patch_attempts} "
                 f"llm_calls_upper_bound={upper}")
    if options.price_in is not None and options.price_out is not None:
        estimated_in = options.loop.max_context_chars // 4
        estimate = upper * (estimated_in * options.price_in
                            + options.max_output_tokens * options.price_out) / 1_000_000
        lines.append(f"estimated_cost_usd={estimate:.6f} "
                     f"(assumes {estimated_in} input and {options.max_output_tokens} output tokens/call)")
    return "\n".join(lines)


def _version() -> str:
    root = Path(__file__).resolve().parents[1]
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                         capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=root,
                                capture_output=True, text=True, check=True).stdout.strip())
    return sha + ("+dirty" if dirty else "")


def _cost(info: list[dict[str, Any]], options: RunOptions) -> float | None:
    if options.price_in is None or options.price_out is None:
        return None
    if not info:
        return 0.0
    if any(call["tokens_in"] is None or call["tokens_out"] is None for call in info):
        return None
    return sum((call["tokens_in"] * options.price_in
                + call["tokens_out"] * options.price_out) / 1_000_000 for call in info)


def _new_row(item: PlannedRun, options: RunOptions, version: str) -> dict[str, Any]:
    run_id = str(uuid5(NAMESPACE_URL, f"emend-eval:{options.seed}:{item.case.id}:{item.config}:{item.repeat}"))
    return {
        "run_id": run_id, "planned_index": item.index,
        "case_id": item.case.id, "config": item.config, "repeat": item.repeat,
        "seed": options.seed,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "outcome": "harness_error", "attempts_recorded": 0, "first_attempt_pass": False,
        "llm_calls": 0, "llm_timeouts": 0, "deferrals": 0, "attempts": [],
        "model": None, "max_output_tokens": options.max_output_tokens,
        "timeout_s": options.llm_timeout_s, "temperature": "unset",
        "context": {"frames": 0, "function_pieces": 0, "window_pieces": 0,
                    "related_sites": 0, "primary_chars": 0, "related_chars": 0,
                    "deps": 0, "deps_chars": 0, "class_chars": 0,
                    "context_empty": True},
        "diff": {"files": 0, "lines_added": 0, "lines_removed": 0},
        "matches_ground_truth": None,
        "tests": {"target_passed": 0, "target_failed": 0, "regression_count": 0},
        "sandbox_ms": 0, "harness_version": version,
        "estimated_cost_usd": None,
        "tags": list(item.case.tags), "contamination_risk": item.case.contamination_risk,
    }


def _llm_for(item: PlannedRun, options: RunOptions, script: dict[str, Any] | None):
    if options.llm and options.llm.startswith("fake:"):
        assert script is not None
        return ScriptedLLM(responses_for(script, item.case.id, item.config, item.repeat)), "fake:scripted"
    if options.llm != "env":
        raise ValueError("real LLM runs require --llm env; otherwise use --llm fake:<file>")
    model = os.environ.get("LLM_MODEL")
    if not model:
        raise ValueError("LLM_MODEL is required for --llm env")
    return LangChainLLM(model, timeout_s=options.llm_timeout_s,
                        max_tokens=options.max_output_tokens), model


def _clear_readonly_and_retry(func, path, exc_info) -> None:
    """Retry Windows read-only Git objects during best-effort workspace cleanup."""
    if not isinstance(exc_info[1], PermissionError):
        return
    try:
        os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR)
        func(path)
    except OSError:
        pass


async def run_one(item: PlannedRun, options: RunOptions, version: str,
                  script: dict[str, Any] | None) -> dict[str, Any]:
    row = _new_row(item, options, version)
    root = None
    try:
        case = load_case(item.case.directory, ready=True)
        prepared = load_prepared(case)
        llm, row["model"] = _llm_for(item, options, script)
        runner = SandboxRunner(case, prepared.image, mode=options.sandbox,
                               trusted=options.trusted)
        root = Path(tempfile.mkdtemp(prefix="emend-eval-workspace-"))
        workspace = GitWorkspace(root, prepared.remote_url, auth_header=None)
        await asyncio.to_thread(workspace.ensure_mirror)
        job_id = uuid4()
        worktree, sha = await asyncio.to_thread(
            workspace.add_worktree, job_id, "base", f"emend/eval-{job_id.hex}"
        )
        try:
            if sha != prepared.sha:
                raise CaseError("prepared base SHA differs from case SHA")
            event = ErrorEvent.model_validate(json.loads(
                (case.directory / "error.json").read_text(encoding="utf-8")))
            mapped = select_frames(event, worktree, list(case.path_mappings))
            if mapped is None:
                row["outcome"] = "no_context"
                row["estimated_cost_usd"] = _cost([], options)
                return row
            loop_result = await run_patch_loop(
                workspace, worktree, mapped, llm, configuration(item.config), options.loop
            )
            row.update({
                "outcome": loop_result.outcome,
                "attempts_recorded": loop_result.attempts_recorded,
                "llm_calls": loop_result.llm_calls,
                "llm_timeouts": loop_result.llm_timeouts,
                "deferrals": loop_result.deferrals,
                "attempts": loop_result.attempt_info,
                "context": loop_result.context_stats,
                "estimated_cost_usd": _cost(loop_result.attempt_info, options),
            })
            if loop_result.diff is not None:
                row["diff"] = diff_stats(loop_result.diff)
                row["matches_ground_truth"] = ground_truth_match(case, loop_result.diff)
                if not options.no_store_diffs:
                    row["patch_diff"] = loop_result.diff
            if loop_result.outcome == "patched":
                outcome, counts, elapsed = await asyncio.to_thread(
                    score_patch, case, runner, worktree, timeout_s=options.timeout_s
                )
                row["outcome"], row["tests"], row["sandbox_ms"] = outcome, counts, elapsed
                row["first_attempt_pass"] = outcome == "passed" and loop_result.attempts_recorded == 1
            return row
        finally:
            if not options.keep_workdir:
                await asyncio.to_thread(workspace.remove_worktree, job_id)
    except Exception as exc:
        # Never persist exception text: providers may include keys, prompts or code.
        row["outcome"] = "harness_error"
        row["harness_error_class"] = type(exc).__name__
        return row
    finally:
        if root is not None and not options.keep_workdir:
            shutil.rmtree(root, onerror=_clear_readonly_and_retry)
        elif root is not None:
            row["workdir"] = str(root)


def _read_existing(path: Path) -> tuple[list[dict[str, Any]], set[tuple[str, str, int, int]]]:
    if not path.exists():
        return [], set()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    keys = {(row["case_id"], row["config"], row["repeat"], row["seed"]) for row in rows}
    return rows, keys


async def run_experiment(cases: list[Case], options: RunOptions,
                         output: Path) -> tuple[int, str | None]:
    plan = plan_runs(cases, options)
    if options.dry_run:
        print(dry_run_text(plan, options))
        return 0, None
    if options.sandbox == "local" and not options.trusted:
        raise ValueError("local sandbox requires --i-trust-these-cases")
    if options.max_cost_usd is not None and (options.price_in is None or options.price_out is None):
        raise ValueError("--max-cost-usd requires --price-in and --price-out")
    if not options.llm or (options.llm != "env" and not options.llm.startswith("fake:")):
        raise ValueError("use --llm env explicitly or --llm fake:<file>")
    script = load_script(Path(options.llm[5:])) if options.llm.startswith("fake:") else None
    rows, existing = _read_existing(output) if output.exists() else ([], set())
    if rows and not options.resume:
        raise ValueError("results file exists; pass --resume to append missing triples")
    running_cost = sum(row.get("estimated_cost_usd") or 0 for row in rows)
    if options.max_cost_usd is not None and any(row.get("estimated_cost_usd") is None for row in rows):
        raise ValueError("cannot enforce cost cap: existing row has unknown token usage")
    output.parent.mkdir(parents=True, exist_ok=True)
    version = _version()
    written = 0
    consecutive = 0
    for old in reversed(rows):
        if old.get("outcome") not in _CIRCUIT_OUTCOMES:
            break
        consecutive += 1
    if consecutive >= options.max_consecutive_failures:
        return 0, f"circuit breaker already open after {consecutive} consecutive failures"
    with output.open("a", encoding="utf-8") as stream:
        for item in plan:
            key = item.case.id, item.config, item.repeat, options.seed
            if key in existing:
                continue
            if options.max_runs is not None and written >= options.max_runs:
                return written, "max-runs reached"
            if options.max_cost_usd is not None and running_cost >= options.max_cost_usd:
                return written, "max-cost-usd reached"
            row = await run_one(item, options, version, script)
            if row["outcome"] not in OUTCOMES:
                row["outcome"] = "harness_error"
            stream.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            written += 1
            existing.add(key)
            if options.max_cost_usd is not None:
                if row["estimated_cost_usd"] is None:
                    return written, "cost cap cannot be enforced: token usage unknown"
                running_cost += row["estimated_cost_usd"]
            consecutive = consecutive + 1 if row["outcome"] in _CIRCUIT_OUTCOMES else 0
            if consecutive >= options.max_consecutive_failures:
                return written, f"circuit breaker: {consecutive} consecutive unavailable/timeout/harness errors"
    return written, None
