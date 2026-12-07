"""Offline mirror of the production patch loop.

Deliberate differences: no DB or JobAttempt rows, no push/PR, offline deferral
waits are injectable, context layers are per-run data rather than an environment
constant, and metadata is returned for scoring. Retry, feedback, dependency
context and edit behavior mirror job.py::_JobRun._patch_loop (from line 687),
while transient deferral mirrors _JobRun.execute/_defer (lines 513-562).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from emend.domain.error_event import ErrorEvent, Frame
from emend.analysis.deps import build_dependency_context
from emend.domain.paths import UnsafePathError, apply_path_mappings, guarded_path, normalize_frame_path
from emend.db.models import GUARDRAIL_DEFAULTS
from emend.fixer.context import build_context_ex
from emend.fixer.llm import (
    FixProposal, LLMEmptyResponse, LLMResult, LLMTemporarilyUnavailable,
    ProposalError, build_prompt, llm_complete_with_info, parse_proposal,
)
from emend.fixer.patch import PatchError, apply_edits
from emend.fixer.related import find_call_sites, render_related
from emend.fixer.syntax import check_syntax
from emend.gitops.workspace import GitWorkspace

from evaluation.configurations import ContextConfiguration


# Whitespace-normalized source of _JobRun._patch_loop at B2 implementation time.
# Refresh only after comparing this mirror with production; see the tool below.
PRODUCTION_PATCH_LOOP_SHA256 = "615dcbdb24f7915e937fd3d4fad8ce1cfd093c48563a24ea2cef7edca5be20fc"


def select_frames(event: ErrorEvent, worktree: Path,
                  path_mappings: list[dict[str, str]]) -> ErrorEvent | None:
    """Mirror _JobRun._analyze with the production path helpers and frame order."""
    mapped: list[Frame] = []
    for frame in event.frames:
        if not frame.in_app:
            continue
        rel = apply_path_mappings(normalize_frame_path(frame.filename), path_mappings)
        if not rel:
            continue
        try:
            target = guarded_path(worktree, rel)
        except UnsafePathError:
            continue
        if not target.is_file():
            continue
        mapped.append(frame.model_copy(update={"filename": rel}))
    return event.model_copy(update={"frames": mapped}) if mapped else None


@dataclass(frozen=True)
class LoopOptions:
    max_attempts: int = GUARDRAIL_DEFAULTS["max_attempts"]
    max_files: int = GUARDRAIL_DEFAULTS["max_files"]
    max_diff_lines: int = GUARDRAIL_DEFAULTS["max_diff_lines"]
    max_context_chars: int = 60_000
    max_deferrals: int = 5


@dataclass
class LoopResult:
    outcome: str
    attempts_recorded: int = 0
    llm_calls: int = 0
    llm_timeouts: int = 0
    deferrals: int = 0
    attempt_info: list[dict[str, Any]] = field(default_factory=list)
    proposal: FixProposal | None = None
    diff: str | None = None
    context_stats: dict[str, Any] = field(default_factory=dict)


class _AttemptFailed(Exception):
    pass


def _failure_kind(exc: BaseException) -> str:
    if isinstance(exc, LLMEmptyResponse):
        return "llm_empty"
    if isinstance(exc, ProposalError):
        return "invalid_proposal"
    if isinstance(exc, _AttemptFailed):
        return "syntax_error"
    if isinstance(exc, PatchError):
        # PatchError only carries `reason`; these are the actual path/size guards
        # in patch.py. Other PatchErrors (e.g. search text not found) are edit_failed.
        guarded = (
            "too many files changed", "diff too large", "path is denied",
            "path escapes repository root", "absolute or drive path not allowed",
            "path passes through a symlink", "NUL byte in path",
        )
        return "guardrail_rejected" if any(s in exc.reason for s in guarded) else "edit_failed"
    return "harness_error"


def _info(result: LLMResult | None, attempt: int, error_class: str | None = None) -> dict[str, Any]:
    return {
        "attempt": attempt,
        "finish_reason": result.finish_reason if result else None,
        "tokens_in": result.input_tokens if result else None,
        "tokens_out": result.output_tokens if result else None,
        "tokens_reasoning": result.reasoning_tokens if result else None,
        "latency_ms": result.latency_ms if result else None,
        "error_class": error_class,
    }


async def run_patch_loop(
    workspace: GitWorkspace, worktree: Path, event: ErrorEvent, llm: Any,
    config: ContextConfiguration, options: LoopOptions,
    *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> LoopResult:
    """One retry loop, preserving production prompt, reset and deferral semantics."""
    result = LoopResult("harness_error")
    analyzer = None
    if config.use_function_locator:
        from emend.analysis.functions import build_default_locator

        analyzer = build_default_locator()
    context_result = await asyncio.to_thread(
        build_context_ex, worktree, event.frames, analyzer, options.max_context_chars
    )
    context = context_result.text
    related = ""
    related_sites = 0
    layers = config.active_layers
    related_budget = min(15_000, max(0, options.max_context_chars - len(context)))
    if "usage" in layers and related_budget > 0:
        try:
            sites = await asyncio.wait_for(
                asyncio.to_thread(find_call_sites, workspace, worktree,
                                  context_result.pieces, 5, 2, related_budget), timeout=20.0,
            )
            related = render_related(sites, related_budget)
            related_sites = len(sites) if related else 0
        except Exception:
            pass  # Production continues without related context, including timeout.
    dependencies = ""
    deps_count = deps_chars = class_chars = 0
    dependency_budget = min(
        10_000, options.max_context_chars // 5,
        max(0, options.max_context_chars - len(context) - len(related)),
    )
    if layers.intersection({"deps", "class"}) and dependency_budget > 0 and any(
        piece.kind == "function" for piece in context_result.pieces
    ):
        try:
            dependency_result = await asyncio.wait_for(
                asyncio.to_thread(
                    build_dependency_context, worktree, context_result.pieces,
                    layers, dependency_budget,
                ),
                timeout=20.0,
            )
            dependencies = dependency_result.text
            deps_count = dependency_result.deps
            deps_chars = dependency_result.deps_chars
            class_chars = dependency_result.class_chars
        except Exception:
            pass  # Production continues without dependency context, including timeout.
    result.context_stats = {
        "frames": len(event.frames),
        "function_pieces": sum(p.kind == "function" for p in context_result.pieces),
        "window_pieces": sum(p.kind == "window" for p in context_result.pieces),
        "related_sites": related_sites,
        "primary_chars": len(context),
        "related_chars": len(related),
        "deps": deps_count,
        "deps_chars": deps_chars,
        "class_chars": class_chars,
        "context_empty": not bool(context),
    }
    previous_error: str | None = None
    consecutive_deferrals = 0
    # Mirrors _patch_loop's for n=done+1..max_attempts; on a deferral, execute()
    # resumes the job with the same n and previous_error from _attempt_history().
    n = 1
    while n <= options.max_attempts:
        proposal: FixProposal | None = None
        diff: str | None = None
        error: str | None = None
        error_kind: str | None = None
        error_class: str | None = None
        llm_result: LLMResult | None = None
        try:
            result.llm_calls += 1
            llm_result = await llm_complete_with_info(
                llm, build_prompt(event, context, previous_error, related or None,
                                  dependencies or None)
            )
            consecutive_deferrals = 0
            if not llm_result.text.strip():
                raise LLMEmptyResponse(llm_result)
            proposal = parse_proposal(llm_result.text)
            changed = await asyncio.to_thread(
                apply_edits, worktree, proposal.edits, options.max_files, options.max_diff_lines
            )
            diff = await asyncio.to_thread(workspace.diff, worktree)
            for rel in changed:
                msg = await asyncio.to_thread(check_syntax, worktree / rel)
                if msg:
                    raise _AttemptFailed(msg.replace(str(worktree / rel), rel, 1))
        except LLMTemporarilyUnavailable as exc:
            result.deferrals += 1
            if exc.kind == "timed out":
                result.llm_timeouts += 1
            result.attempt_info.append(_info(None, n, type(exc).__name__))
            consecutive_deferrals += 1
            if consecutive_deferrals >= options.max_deferrals:
                result.outcome = "llm_timeout" if exc.kind == "timed out" else "llm_unavailable"
                return result
            # _defer uses llm_defer_delay; import lazily to keep normal harness
            # imports limited to production patch building blocks.
            from emend.worker.job import llm_defer_delay

            await sleep(llm_defer_delay(exc.retry_after_s))
            continue
        except (ProposalError, PatchError, _AttemptFailed) as exc:
            error = str(exc)
            error_kind = _failure_kind(exc)
            error_class = type(exc).__name__
            await asyncio.to_thread(workspace.reset, worktree)
        except Exception as exc:
            # Production execute() fails the job without recording this attempt.
            # Keep only the exception class; provider text can contain secrets.
            result.attempt_info.append(_info(llm_result, n, type(exc).__name__))
            result.outcome = "harness_error"
            return result
        result.attempt_info.append(_info(llm_result, n, error_class))
        result.attempts_recorded = n
        if error is None:
            assert proposal is not None
            result.outcome = "patched"
            result.proposal = proposal
            result.diff = diff
            return result
        previous_error = error
        result.outcome = error_kind or "harness_error"
        n += 1
    return result
