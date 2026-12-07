"""Capture deterministic, source-located failures from a prepared buggy commit."""

from __future__ import annotations

import json
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from emend.domain.error_event import ErrorEvent
from emend.domain.paths import UnsafePathError, apply_path_mappings, guarded_path, normalize_frame_path
from emend.gitops.workspace import GitWorkspace

from evaluation.prepare import PreparedCase
from evaluation.sandbox import SandboxRunner, TestOutput
from evaluation.schema import Case, CaseError


_FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+), in (.+)$', re.MULTILINE)
_EXCEPTION = re.compile(r'^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))(?::\s*(.*))?$')


@dataclass(frozen=True)
class CapturedFailure:
    event: ErrorEvent
    signature: tuple[object, ...]


def _repo_frame(raw: str, worktree: Path, case: Case) -> tuple[str, bool] | None:
    normalized = normalize_frame_path(raw)
    if "/site-packages/" in normalized or "/dist-packages/" in normalized:
        return normalized, False
    mappings = list(case.path_mappings)
    if not any(normalized.startswith(mapping["from"]) for mapping in mappings):
        return None  # Unmapped container paths fail closed.
    rel = apply_path_mappings(normalized, mappings)
    try:
        path = guarded_path(worktree, rel)
    except UnsafePathError:
        return None
    if not path.is_file():
        return None
    relative = path.relative_to(worktree.resolve()).as_posix()
    is_test = "tests" in Path(relative).parts or Path(relative).name.startswith("test_")
    return relative, not is_test


def capture_failure(output: TestOutput, worktree: Path, case: Case,
                    *, allow_assertion: bool = False) -> CapturedFailure:
    if output.timed_out:
        raise CaseError("target test timed out")
    if output.returncode != 1 or not output.junit_xml:
        raise CaseError("target test must fail once and produce JUnit XML")
    try:
        root = ET.fromstring(output.junit_xml)
    except ET.ParseError as exc:
        raise CaseError("invalid JUnit XML") from exc
    failures = root.findall(".//testcase/failure") + root.findall(".//testcase/error")
    if len(failures) != 1:
        raise CaseError("target must have exactly one failing test")
    failure = failures[0]
    trace = failure.text or ""
    exception_line = next((line.strip() for line in reversed(trace.splitlines())
                           if _EXCEPTION.match(line.strip())), None)
    if exception_line is None:
        raise CaseError("no exception type in native traceback")
    match = _EXCEPTION.match(exception_line)
    assert match is not None
    exception_type, exception_value = match.groups()
    exception_value = exception_value or ""
    if exception_type == "AssertionError" and not allow_assertion:
        raise CaseError("AssertionError-only target rejected; use --allow-assertion")
    frames = []
    for raw, line, function in _FRAME.findall(trace):
        selected = _repo_frame(raw, worktree, case)
        if selected is None:
            continue
        relative, in_app = selected
        frames.append({"filename": relative, "lineno": int(line),
                       "function": function.strip(), "in_app": in_app})
    if not any(frame["in_app"] for frame in frames):
        raise CaseError("no non-test in-repo source frame in traceback")
    # Preserve traceback order (outer to inner); never infer from test assertions.
    payload = {
        "exception": {"type": exception_type, "value": exception_value},
        "stacktrace": frames,
    }
    event = ErrorEvent.model_validate(payload)
    signature = (event.exception_type, event.exception_value,
                 tuple((frame.filename, frame.lineno, frame.function, frame.in_app)
                       for frame in event.frames))
    return CapturedFailure(event, signature)


def _passing_tests(output: TestOutput) -> list[str]:
    if output.timed_out or output.returncode != 0 or not output.junit_xml:
        raise CaseError("regression command must pass and produce JUnit XML")
    try:
        root = ET.fromstring(output.junit_xml)
    except ET.ParseError as exc:
        raise CaseError("invalid regression JUnit XML") from exc
    if root.findall(".//testcase/failure") or root.findall(".//testcase/error"):
        raise CaseError("regression tests failed")
    names = [f"{node.get('classname', '')}::{node.get('name', '')}"
             for node in root.findall(".//testcase") if node.find("skipped") is None]
    if not names:
        raise CaseError("regression command passed no tests")
    return names


def build_case(case: Case, prepared: PreparedCase, *, sandbox: str = "docker",
               trusted: bool = False, allow_assertion: bool = False,
               timeout_s: float = 120) -> ErrorEvent:
    runner = SandboxRunner(case, prepared.image, mode=sandbox, trusted=trusted)
    with tempfile.TemporaryDirectory(prefix="emend-eval-workspace-") as temporary:
        workspace = GitWorkspace(Path(temporary), prepared.remote_url, auth_header=None)
        workspace.ensure_mirror()
        job_id = uuid4()
        worktree, base_sha = workspace.add_worktree(job_id, "base", f"emend/eval-{job_id.hex}")
        try:
            if base_sha != prepared.sha:
                raise CaseError("prepared base SHA differs from case SHA")
            captured = []
            for target in case.target_tests:
                first = capture_failure(runner.run(worktree, case.test_cmd, target=target,
                                                   timeout_s=timeout_s), worktree, case,
                                        allow_assertion=allow_assertion)
                second = capture_failure(runner.run(worktree, case.test_cmd, target=target,
                                                    timeout_s=timeout_s), worktree, case,
                                         allow_assertion=allow_assertion)
                if first.signature != second.signature:
                    raise CaseError(f"nondeterministic target test: {target}")
                captured.append(first)
            regression = _passing_tests(runner.run(worktree, case.regression_cmd,
                                                   timeout_s=timeout_s))
        finally:
            workspace.remove_worktree(job_id)
    event = captured[0].event
    (case.directory / "error.json").write_text(
        json.dumps(event.model_dump(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (case.directory / "baseline_passing.json").write_text(
        json.dumps({"passed": regression}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return event
