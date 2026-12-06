"""Sandbox scoring and diff summaries for one patched worktree."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from evaluation.sandbox import SandboxRunner, TestOutput
from evaluation.schema import Case


def diff_stats(diff: str | None) -> dict[str, int]:
    lines = (diff or "").splitlines()
    return {
        "files": sum(line.startswith("diff --git ") for line in lines),
        "lines_added": sum(line.startswith("+") and not line.startswith("+++") for line in lines),
        "lines_removed": sum(line.startswith("-") and not line.startswith("---") for line in lines),
    }


def normalized_diff(diff: str) -> tuple[str, ...]:
    """Compare paths and changed lines, ignoring Git indices and hunk offsets."""
    return tuple(
        line.rstrip() for line in diff.splitlines()
        if line.startswith(("diff --git ", "+", "-"))
        and not line.startswith(("+++", "---"))
    )


def ground_truth_match(case: Case, diff: str | None) -> bool | None:
    truth = case.directory / "fix.diff"
    if not truth.is_file():
        return None
    return normalized_diff(diff or "") == normalized_diff(truth.read_text(encoding="utf-8"))


def _counts(output: TestOutput) -> tuple[int, int]:
    if output.timed_out:
        raise TimeoutError("sandbox timed out")
    if output.junit_xml is None or output.returncode not in (0, 1):
        raise ValueError("sandbox command did not produce usable JUnit XML")
    try:
        root = ET.fromstring(output.junit_xml)
    except ET.ParseError as exc:
        raise ValueError("sandbox returned malformed JUnit XML") from exc
    cases = root.findall(".//testcase")
    failed = sum(c.find("failure") is not None or c.find("error") is not None for c in cases)
    skipped = sum(c.find("skipped") is not None for c in cases)
    passed = len(cases) - failed - skipped
    if not cases or (output.returncode == 0 and failed) or (output.returncode == 1 and not failed):
        raise ValueError("sandbox result and JUnit XML disagree")
    return passed, failed


def score_patch(case: Case, runner: SandboxRunner, worktree: Path,
                *, timeout_s: float = 120) -> tuple[str, dict[str, int], int]:
    """Return outcome, test counts and sandbox wall time in milliseconds."""
    started = time.monotonic()
    summary = {"target_passed": 0, "target_failed": 0, "regression_count": 0}
    try:
        for target in case.target_tests:
            passed, failed = _counts(runner.run(worktree, case.test_cmd, target=target,
                                                timeout_s=timeout_s))
            summary["target_passed"] += passed
            summary["target_failed"] += failed
        if summary["target_failed"]:
            return "tests_failed", summary, int((time.monotonic() - started) * 1000)
        passed, failed = _counts(runner.run(worktree, case.regression_cmd,
                                            timeout_s=timeout_s))
        summary["regression_count"] = failed
        return ("regression" if failed else "passed"), summary, int((time.monotonic() - started) * 1000)
    except TimeoutError:
        return "sandbox_timeout", summary, int((time.monotonic() - started) * 1000)
