"""Fix job pipeline: prepare a worktree, ask the LLM for a patch, push a branch / draft PR.

Every job state change is a conditional UPDATE (``WHERE id=:id AND state=:expected``).
If it matches no row the job was changed elsewhere (e.g. cancelled), so the worker
stops, cleans up and returns the job's current state.

Safety: the repository's code is never executed (static syntax check only), only
``emend/*`` branches are pushed, PRs are always drafts labelled
``emend:unverified``, and the auth header never reaches the DB or the logs.
"""

import asyncio
import logging
import re
import secrets
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from emend.config import IMPACT_NOTE, IMPACT_NOTE_TIMEOUT_S, RELATED_CONTEXT, related_layers
from emend.db.models import (
    ACTIVE_JOB_STATES,
    ErrorEvent as ErrorEventRow,
    ErrorGroup,
    FixJob,
    GroupStatus,
    JobAttempt,
    JobState,
    Project,
    ProjectMode,
)
from emend.domain.error_event import ErrorEvent, Frame
from emend.domain.paths import (
    UnsafePathError,
    apply_path_mappings,
    guarded_path,
    normalize_frame_path,
)
from emend.domain.text_safety import sanitize_inline_text, sanitize_plain_text
from emend.fixer.context import build_context_ex
from emend.fixer.ai_config import LLMConfigError
from emend.fixer.llm import (
    FixProposal,
    LLMClient,
    LLMEmptyResponse,
    LLMResult,
    LLMTemporarilyUnavailable,
    ProposalError,
    build_prompt,
    llm_complete_with_info,
    parse_proposal,
)
from emend.fixer.patch import PatchError, apply_edits
from emend.fixer.syntax import check_syntax
from emend.github_app.config import AppConfigError
from emend.gitops.provider import GitProvider, ProviderError
from emend.gitops.workspace import BaseBranchNotFound, GitError, GitWorkspace

logger = logging.getLogger(__name__)

# arq ``job_timeout`` (WorkerSettings uses this value). The project lock must outlive
# a job that runs to its timeout, so its TTL is derived from it.
JOB_TIMEOUT_S = 1800
LOCK_TTL_S = JOB_TIMEOUT_S + 120
PR_LABELS = ["emend:unverified"]
UNVERIFIED_LINE = "⚠️ Not verified by running code."
NO_FRAMES_REASON = "no in-app frames found in repository"
CANCELLED_REASON = "cancelled or timed out"
DEFERRED_TOO_LONG_REASON = "project busy: deferred too long"
LLM_DEFER_MIN_S = 10
LLM_DEFER_MAX_S = 600
LLM_DEFER_DEFAULT_S = 60
WORKER_INTERRUPTED_REASON = "worker interrupted"
_INTERRUPTIBLE_STATES = frozenset(ACTIVE_JOB_STATES - {JobState.QUEUED})
_KNOWN_ERRORS = (GitError, ProviderError, PatchError, ProposalError, AppConfigError, LLMConfigError)
CANCEL_UPDATE_TIMEOUT_S = 10.0
_MAX_REASON = 500
_IMPACT_REASONS = frozenset({
    "ok", "off", "no_diff", "timeout", "llm_error", "invalid_output",
    "sanitize_error",
})


# -- locking -----------------------------------------------------------------


class Locker(Protocol):
    async def acquire(self, key: str, ttl_s: int) -> bool: ...

    async def release(self, key: str) -> None: ...


class InMemoryLocker:
    """Single-process locker (tests / dev). Entries expire after ``ttl_s``."""

    def __init__(self) -> None:
        self._expiry: dict[str, float] = {}

    async def acquire(self, key: str, ttl_s: int) -> bool:
        now = time.monotonic()
        expires = self._expiry.get(key)
        if expires is not None and expires > now:
            return False
        self._expiry[key] = now + ttl_s
        return True

    async def release(self, key: str) -> None:
        self._expiry.pop(key, None)


_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class RedisLocker:
    """``SET key token NX EX ttl``; release deletes only if the token still matches.

    One token per key per instance: while this instance holds a key, a second
    ``acquire`` on it returns False without touching Redis, so a stale holder can
    never release a newer acquisition made through the same instance.
    """

    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self._tokens: dict[str, str] = {}

    async def acquire(self, key: str, ttl_s: int) -> bool:
        if key in self._tokens:
            return False
        token = secrets.token_hex(16)
        ok = await self._redis.set(key, token, nx=True, ex=ttl_s)
        if ok:
            self._tokens[key] = token
            return True
        return False

    async def release(self, key: str) -> None:
        token = self._tokens.pop(key, None)
        if token is None:
            return
        await self._redis.eval(_RELEASE_LUA, 1, key, token)


# -- public API --------------------------------------------------------------


class Deferred(Exception):
    """The job could not run now and is back in QUEUED; retry later.

    ``delay_s`` is the suggested wait (None: the caller's default, used for "project
    locked"); ``reason`` is the ``failure_reason`` to use if the deferrals run out.
    """

    def __init__(
        self,
        message: str = "deferred",
        *,
        delay_s: float | None = None,
        reason: str = DEFERRED_TOO_LONG_REASON,
    ) -> None:
        super().__init__(message)
        self.delay_s = delay_s
        self.reason = reason


def llm_defer_delay(retry_after_s: float | None) -> int:
    """Seconds to wait before retrying a job whose LLM call was rate limited/overloaded."""
    if retry_after_s is None:
        return LLM_DEFER_DEFAULT_S
    return int(min(max(retry_after_s, LLM_DEFER_MIN_S), LLM_DEFER_MAX_S))


@dataclass
class WorkerDeps:
    session_factory: async_sessionmaker[AsyncSession]
    provider: GitProvider
    llm: LLMClient
    locker: Locker
    workspace_root: Path
    max_context_chars: int = 60_000
    function_analyzer: Any | None = None


_BRANCH_UNSAFE_RE = re.compile(r"[^0-9A-Za-z_-]")


def branch_name(external_id: str, job_id: UUID) -> str:
    # Generic external ids are 32 hex chars already; sanitize defensively anyway so a
    # future source with odd ids can never yield an invalid ref name.
    safe = _BRANCH_UNSAFE_RE.sub("-", external_id[:16]) or "x"
    return f"emend/err-{safe}-{job_id.hex[:8]}"


async def run_fix_job(job_id: UUID, deps: WorkerDeps) -> JobState:
    async with deps.session_factory() as s:
        job = await s.get(FixJob, job_id)
        if job is None:
            raise LookupError(f"fix job {job_id} not found")
        if job.state != JobState.QUEUED:
            logger.info("job %s is %s, not QUEUED; skipping", job_id, job.state.value)
            return job.state
        project = await s.get(Project, job.project_id)
        group = await s.get(ErrorGroup, job.group_id)
        if project is None or group is None:
            raise LookupError(f"project or group missing for job {job_id}")

    lock_key = f"project:{project.id}"
    if not await deps.locker.acquire(lock_key, LOCK_TTL_S):
        logger.info("project %s is locked; deferring job %s", project.id, job_id)
        raise Deferred(lock_key)
    run: _JobRun | None = None
    try:
        run = _JobRun(job_id, project, group, deps)
        return await run.execute()
    finally:
        if run is not None:
            await run.cleanup()
        try:
            await deps.locker.release(lock_key)
        except Exception:
            logger.exception("failed to release lock %s", lock_key)


async def give_up_deferred_job(
    job_id: UUID,
    session_factory: async_sessionmaker[AsyncSession],
    reason: str = DEFERRED_TOO_LONG_REASON,
) -> bool:
    """Cancel a job that stayed QUEUED because it was deferred too many times.

    ``reason`` names the cause (project busy, LLM unavailable) and is stored as the
    job's ``failure_reason``.

    Conditional updates only: QUEUED -> CANCELLED, then its group fixing -> open.
    Returns True if the job was cancelled by this call.
    """
    async with session_factory() as s:
        job = await s.get(FixJob, job_id)
        if job is None:
            return False
        group_id = job.group_id
        res = await s.execute(
            update(FixJob)
            .where(FixJob.id == job_id, FixJob.state == JobState.QUEUED)
            .values(
                state=JobState.CANCELLED,
                failure_reason=reason[:_MAX_REASON],
                finished_at=_now(),
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:
            await s.rollback()
            return False
        await s.execute(
            update(ErrorGroup)
            .where(ErrorGroup.id == group_id, ErrorGroup.status == GroupStatus.fixing)
            .values(status=GroupStatus.open)
            .execution_options(synchronize_session=False)
        )
        await s.commit()
    logger.warning("job %s cancelled: %s", job_id, reason[:_MAX_REASON])
    return True


async def fail_interrupted_job(job_id: UUID, deps: WorkerDeps) -> bool:
    """Fail a job left mid-pipeline by a worker that died (OOM, node loss, SIGKILL).

    Called by the arq task on a re-run (``job_try > 1``): a previous try started the
    pipeline and never reached a terminal state. Conditional updates only:
    PREPARING..PUSHING -> FAILED, then its group fixing -> open. QUEUED jobs (e.g. a
    re-run after a deferral) are left alone. On success the dead try's worktree is
    removed best effort (local git ops only, no auth). The project lock it may have
    held is not touched: it expires after ``LOCK_TTL_S``.
    Returns True if the job was failed by this call.
    """
    async with deps.session_factory() as s:
        job = await s.get(FixJob, job_id)
        if job is None:
            return False
        group_id, project_id = job.group_id, job.project_id
        res = await s.execute(
            update(FixJob)
            .where(FixJob.id == job_id, FixJob.state.in_(_INTERRUPTIBLE_STATES))
            .values(
                state=JobState.FAILED,
                failure_reason=WORKER_INTERRUPTED_REASON,
                finished_at=_now(),
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:
            await s.rollback()
            return False
        await s.execute(
            update(ErrorGroup)
            .where(ErrorGroup.id == group_id, ErrorGroup.status == GroupStatus.fixing)
            .values(status=GroupStatus.open)
            .execution_options(synchronize_session=False)
        )
        await s.commit()
        project = await s.get(Project, project_id)
        repo = project.repo_full_name if project is not None else None
    logger.warning("job %s failed: %s", job_id, WORKER_INTERRUPTED_REASON)
    if repo is not None:
        try:
            ws = GitWorkspace(deps.workspace_root, deps.provider.clone_url(repo), None)
            await asyncio.to_thread(ws.remove_worktree, job_id)
        except Exception as exc:
            logger.warning(
                "job %s: failed to remove interrupted worktree: %s",
                job_id, type(exc).__name__,
            )
    return True


# -- pipeline ----------------------------------------------------------------


class _Aborted(Exception):
    """A conditional state update matched no row: the job was changed elsewhere."""


class _AttemptFailed(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _render_body(
    job_id: UUID, proposal: FixProposal, attempts: int, error_title: str,
    impact_note: str | None = None,
) -> str:
    body = "\n".join(
        [
            f"## Emend: {sanitize_inline_text(error_title, max_len=200)}",
            "",
            "### Root cause",
            sanitize_inline_text(proposal.root_cause, max_len=600),
            "",
            "### Summary",
            sanitize_inline_text(proposal.summary, max_len=1000),
            "",
            f"Attempts: {attempts}",
            "",
            UNVERIFIED_LINE,
            "",
            "This patch was produced automatically and only checked for syntax. "
            "Review it carefully before merging.",
            "",
            f"Emend job: `{job_id}`",
        ]
    )
    return body if not impact_note else body + "\n\n" + impact_note


class _JobRun:
    def __init__(
        self, job_id: UUID, project: Project, group: ErrorGroup, deps: WorkerDeps
    ) -> None:
        self.job_id = job_id
        self.project = project
        self.group = group
        self.deps = deps
        self.state = JobState.QUEUED
        self.workspace: GitWorkspace | None = None
        self.worktree: Path | None = None
        self.auth_header: str | None = None
        self.branch = branch_name(group.external_id, job_id)

    # -- db helpers ---------------------------------------------------------

    async def _transition(
        self,
        new: JobState,
        group_status: GroupStatus | None = None,
        expected: frozenset[JobState] | None = None,
        **values: Any,
    ) -> None:
        """Conditional state change. ``expected`` defaults to ``{self.state}``."""
        allowed = expected if expected is not None else frozenset({self.state})
        async with self.deps.session_factory() as s:
            res = await s.execute(
                update(FixJob)
                .where(FixJob.id == self.job_id, FixJob.state.in_(allowed))
                .values(state=new, **values)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:
                await s.rollback()
                logger.warning(
                    "job %s changed elsewhere (expected %s); stopping",
                    self.job_id, self.state.value,
                )
                raise _Aborted()
            if group_status is not None:
                await s.execute(
                    update(ErrorGroup)
                    .where(ErrorGroup.id == self.group.id)
                    .values(status=group_status)
                    .execution_options(synchronize_session=False)
                )
            await s.commit()
            # Update the in-memory state before any further await (session close),
            # so a cancellation landing here sees the committed state.
            old, self.state = self.state, new
        if new != old:
            logger.info("job %s: %s -> %s", self.job_id, old.value, new.value)

    async def _finish(
        self,
        new: JobState,
        group_status: GroupStatus,
        expected: frozenset[JobState] | None = None,
        **values: Any,
    ) -> JobState:
        await self._transition(
            new, group_status, expected=expected, finished_at=_now(), **values
        )
        return new

    async def _current_state(self) -> JobState:
        async with self.deps.session_factory() as s:
            job = await s.get(FixJob, self.job_id)
            return job.state if job is not None else self.state

    async def _record_attempt(
        self,
        n: int,
        proposal: FixProposal | None,
        diff: str | None,
        error: str | None,
    ) -> None:
        async with self.deps.session_factory() as s:
            res = await s.execute(
                update(FixJob)
                .where(FixJob.id == self.job_id, FixJob.state == self.state)
                .values(attempts=n)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:
                await s.rollback()
                raise _Aborted()
            s.add(
                JobAttempt(
                    job_id=self.job_id,
                    n=n,
                    proposal=proposal.model_dump(mode="json") if proposal else None,
                    patch_diff=diff or None,
                    error=error,
                )
            )
            await s.commit()

    async def _attempt_history(self) -> tuple[int, str | None]:
        """(attempts recorded so far, error of the latest one)."""
        async with self.deps.session_factory() as s:
            job = await s.get(FixJob, self.job_id)
            done = job.attempts if job is not None and job.attempts else 0
            if not done:
                return 0, None
            last = (
                await s.execute(
                    select(JobAttempt.error)
                    .where(JobAttempt.job_id == self.job_id, JobAttempt.n == done)
                    .limit(1)
                )
            ).scalar_one_or_none()
            return done, last

    async def _successful_patch_diff(self, attempt: int) -> str | None:
        """Read only the diff recorded for the final, successful attempt."""
        async with self.deps.session_factory() as s:
            return (
                await s.execute(
                    select(JobAttempt.patch_diff)
                    .where(JobAttempt.job_id == self.job_id,
                           JobAttempt.n == attempt,
                           JobAttempt.error.is_(None))
                    .limit(1)
                )
            ).scalar_one_or_none()

    async def _impact_note(
        self, event: ErrorEvent, proposal: FixProposal, attempt: int
    ) -> str | None:
        """One optional call, isolated from attempts and transient deferral.

        Reasons are the closed _IMPACT_REASONS enum. Cancellation propagates
        without a log line.
        """
        started = time.monotonic()
        note: str | None = None
        reply: LLMResult | None = None
        reason = "off"
        if IMPACT_NOTE == "on":
            async def step() -> tuple[str | None, str, LLMResult | None]:
                from emend.analysis.impact import (
                    build_impact_prompt, diff_paths_are_safe, parse_impact_note,
                    render_impact_note,
                )

                assert self.worktree is not None
                diff = await self._successful_patch_diff(attempt)
                if not diff or not await asyncio.to_thread(
                    diff_paths_are_safe, self.worktree, diff,
                    [edit.path for edit in proposal.edits],
                ):
                    return None, "no_diff", None
                prompt = await asyncio.to_thread(build_impact_prompt, diff, event)
                result = await llm_complete_with_info(self.deps.llm, prompt)
                try:
                    parsed = await asyncio.to_thread(parse_impact_note, result.text)
                except Exception:
                    return None, "invalid_output", result
                try:
                    rendered = await asyncio.to_thread(render_impact_note, parsed)
                except Exception:
                    return None, "sanitize_error", result
                return rendered, "ok", result

            try:
                note, reason, reply = await asyncio.wait_for(step(), timeout=IMPACT_NOTE_TIMEOUT_S)
            except asyncio.TimeoutError:
                reason = "timeout"
            except Exception:
                reason = "llm_error"
        if reason not in _IMPACT_REASONS:
            note, reason = None, "llm_error"

        def count(value: object) -> int | str:
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else "-"

        logger.info(
            "impact job=%s status=%s reason=%s in=%s out=%s ms=%s",
            self.job_id, "ok" if note else "skipped", reason,
            count(reply.input_tokens if isinstance(reply, LLMResult) else None),
            count(reply.output_tokens if isinstance(reply, LLMResult) else None),
            count(int((time.monotonic() - started) * 1000)),
        )
        return note

    async def _latest_event(self) -> ErrorEventRow | None:
        async with self.deps.session_factory() as s:
            return (
                await s.execute(
                    select(ErrorEventRow)
                    .where(ErrorEventRow.group_id == self.group.id)
                    .order_by(ErrorEventRow.received_at.desc(), ErrorEventRow.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

    # -- secrets ------------------------------------------------------------

    def _redact(self, text: str) -> str:
        if self.auth_header:
            text = text.replace(self.auth_header, "***")
            token = self.auth_header.rsplit(None, 1)[-1]
            if token:
                text = text.replace(token, "***")
        return text

    def _reason(self, exc: BaseException, prefix: str = "") -> str:
        if isinstance(exc, BaseBranchNotFound):
            msg = f"base branch '{exc.base_branch}' not found"
        elif isinstance(exc, AppConfigError):
            msg = "github app config cannot be decrypted; check SECRETS_KEY"
        elif isinstance(exc, LLMConfigError):
            msg = str(exc)
        elif isinstance(exc, (GitError, ProviderError, PatchError, ProposalError)):
            # These messages are produced redacted by their modules.
            msg = f"{type(exc).__name__}: {exc}"
        else:
            # Unknown exceptions may carry arbitrary data; keep only the type.
            msg = f"unexpected error: {type(exc).__name__}"
        return self._redact(prefix + msg)[:_MAX_REASON]

    # -- steps --------------------------------------------------------------

    async def execute(self) -> JobState:
        try:
            return await self._pipeline()
        except _Aborted:
            return await self._current_state()
        except LLMTemporarilyUnavailable as exc:
            return await self._defer(exc)
        except Exception as exc:
            if isinstance(exc, _KNOWN_ERRORS):
                logger.warning("job %s failed: %s", self.job_id, self._reason(exc))
            else:
                # Log the traceback as redacted text (not exc_info) so nothing secret
                # can slip into the log through exception args or frame details.
                tb = "".join(traceback.format_exception(exc))
                logger.error(
                    "job %s failed with an unexpected error:\n%s",
                    self.job_id, self._redact(tb),
                )
            try:
                return await self._finish(
                    JobState.FAILED, GroupStatus.open, failure_reason=self._reason(exc)
                )
            except _Aborted:
                return await self._current_state()
        except asyncio.CancelledError:
            # arq job_timeout / shutdown: never leave the job active (it would block
            # the group via the one-active-job index). Best effort, then re-raise.
            logger.warning("job %s: cancelled or timed out", self.job_id)
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._fail_cancelled()), CANCEL_UPDATE_TIMEOUT_S
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "job %s: timed out marking cancelled job failed", self.job_id
                )
            raise

    async def _defer(self, exc: LLMTemporarilyUnavailable) -> JobState:
        """Put the job back to QUEUED and raise ``Deferred`` (no attempt is consumed).

        Returns the current state instead if the job was changed elsewhere.
        """
        delay = llm_defer_delay(exc.retry_after_s)
        try:
            await self._transition(JobState.QUEUED)
        except _Aborted:
            return await self._current_state()
        logger.info(
            "job %s: LLM temporarily unavailable, retry in %ds: %s",
            self.job_id, delay, self._redact(exc.reason)[:200],
        )
        raise Deferred(
            "llm unavailable",
            delay_s=delay,
            reason=f"LLM unavailable: deferred too long ({exc.kind})",
        )

    async def _fail_cancelled(self) -> None:
        try:
            # Any active state: the in-memory state may lag a just-committed transition.
            await self._finish(
                JobState.FAILED,
                GroupStatus.open,
                expected=frozenset(ACTIVE_JOB_STATES),
                failure_reason=CANCELLED_REASON,
            )
        except _Aborted:
            pass
        except Exception as exc:
            logger.warning(
                "job %s: could not mark cancelled job failed: %s",
                self.job_id, self._reason(exc),
            )

    async def cleanup(self) -> None:
        if self.workspace is None:
            return
        try:
            await asyncio.to_thread(self.workspace.remove_worktree, self.job_id)
        except Exception as exc:
            logger.warning(
                "job %s: failed to remove worktree: %s", self.job_id, self._reason(exc)
            )

    async def _pipeline(self) -> JobState:
        await self._transition(JobState.PREPARING)
        project = self.project
        self.auth_header = await self.deps.provider.installation_auth_header(
            project.github_installation_id
        )
        self.workspace = GitWorkspace(
            self.deps.workspace_root,
            self.deps.provider.clone_url(project.repo_full_name),
            self.auth_header,
        )
        await asyncio.to_thread(self.workspace.ensure_mirror)
        self.worktree, base_sha = await asyncio.to_thread(
            self.workspace.add_worktree, self.job_id, project.base_branch, self.branch
        )

        await self._transition(JobState.ANALYZING, base_sha=base_sha)
        event = await self._analyze()
        if event is None:
            return await self._finish(
                JobState.NEEDS_HUMAN, GroupStatus.open, failure_reason=NO_FRAMES_REASON
            )

        await self._transition(JobState.PATCHING)
        result = await self._patch_loop(event)
        if isinstance(result, str):
            return await self._finish(
                JobState.NEEDS_HUMAN,
                GroupStatus.open,
                failure_reason=self._redact(
                    f"all attempts failed; last error: {result}"
                )[:_MAX_REASON],
            )
        proposal, attempts = result

        await self._transition(JobState.PUSHING)
        title = self.group.title
        await asyncio.to_thread(
            self.workspace.commit_all, self.worktree,
            f"fix: {sanitize_plain_text(title, max_len=60)} (emend)"
        )
        await asyncio.to_thread(self.workspace.push, self.worktree, self.branch)
        # Record the branch only once it exists on the remote (kept for humans on failure).
        await self._transition(JobState.PUSHING, branch=self.branch)

        if project.mode == ProjectMode.branch_only:
            return await self._finish(JobState.BRANCH_PUSHED, GroupStatus.branch_pushed)

        impact_note = await self._impact_note(event, proposal, attempts)
        try:
            pr_url = await self.deps.provider.open_pull_request(
                project.github_installation_id,
                project.repo_full_name,
                head=self.branch,
                base=project.base_branch,
                title=f"Emend: {sanitize_inline_text(title, max_len=80)}",
                body=_render_body(self.job_id, proposal, attempts, title[:200], impact_note),
                labels=list(PR_LABELS),
            )
        except Exception as exc:
            reason = self._reason(exc, "push succeeded but PR creation failed: ")
            logger.warning("job %s: %s", self.job_id, reason)
            return await self._finish(JobState.FAILED, GroupStatus.open, failure_reason=reason)
        return await self._finish(JobState.PR_OPENED, GroupStatus.pr_open, pr_url=pr_url)

    async def _analyze(self) -> ErrorEvent | None:
        row = await self._latest_event()
        if row is None:
            return None
        event = ErrorEvent.model_validate(row.normalized)
        assert self.worktree is not None
        mapped: list[Frame] = []
        for frame in event.frames:
            if not frame.in_app:
                continue
            rel = apply_path_mappings(
                normalize_frame_path(frame.filename), self.project.path_mappings or []
            )
            if not rel:
                continue
            try:
                target = guarded_path(self.worktree, rel)
            except UnsafePathError:
                continue
            if not target.is_file():
                continue
            mapped.append(frame.model_copy(update={"filename": rel}))
        if not mapped:
            return None
        return event.model_copy(update={"frames": mapped})

    async def _patch_loop(self, event: ErrorEvent) -> tuple[FixProposal, int] | str:
        """Return (proposal, attempts) on success or the last error message."""
        assert self.workspace is not None and self.worktree is not None
        ws, worktree = self.workspace, self.worktree
        if self.deps.function_analyzer is None:
            context_result = await asyncio.to_thread(
                build_context_ex, worktree, event.frames, None, self.deps.max_context_chars
            )
        else:
            context_result = await asyncio.to_thread(
                build_context_ex,
                worktree,
                event.frames,
                self.deps.function_analyzer,
                self.deps.max_context_chars,
            )
        context = context_result.text
        related = ""
        related_sites = 0
        layers = related_layers(RELATED_CONTEXT)
        related_mode = "usage" if "usage" in layers else "off"
        related_budget = min(15_000, max(0, self.deps.max_context_chars - len(context)))
        if related_mode == "usage" and related_budget > 0:
            try:
                from emend.fixer.related import find_call_sites, render_related

                sites = await asyncio.wait_for(
                    asyncio.to_thread(
                        find_call_sites,
                        ws,
                        worktree,
                        context_result.pieces,
                        5,
                        2,
                        related_budget,
                    ),
                    timeout=20.0,
                )
                related = render_related(sites, related_budget)
                related_sites = len(sites) if related else 0
                if not related:
                    logger.debug("related context empty")
            except Exception:
                logger.debug("related context unavailable; continuing without it", exc_info=True)
        elif related_mode == "usage":
            logger.debug("related context skipped: no remaining context budget")
        dependencies = ""
        deps_count = deps_chars = class_chars = 0
        dependency_budget = min(
            10_000, self.deps.max_context_chars // 5,
            max(0, self.deps.max_context_chars - len(context) - len(related)),
        )
        if layers.intersection({"deps", "class"}) and dependency_budget > 0 and any(
            piece.kind == "function" for piece in context_result.pieces
        ):
            try:
                from emend.analysis.deps import build_dependency_context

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
            except Exception as exc:
                logger.debug("dependency context unavailable: %s", type(exc).__name__)
        logger.info(
            "context stats job=%s context_mode=%s related_context=%s frames=%d function=%d "
            "window=%d related_sites=%d primary_chars=%d related_chars=%d "
            "deps=%d deps_chars=%d class_chars=%d",
            self.job_id,
            "function" if self.deps.function_analyzer is not None else "window",
            ",".join(sorted(layers)) or "off",
            len(event.frames),
            sum(piece.kind == "function" for piece in context_result.pieces),
            sum(piece.kind == "window" for piece in context_result.pieces),
            related_sites,
            len(context),
            len(related),
            deps_count,
            deps_chars,
            class_chars,
        )
        max_attempts = self.project.guardrail("max_attempts")
        max_files = self.project.guardrail("max_files")
        max_diff_lines = self.project.guardrail("max_diff_lines")
        # A job deferred (LLM unavailable) after some failed attempts resumes after them.
        done, previous_error = await self._attempt_history()
        for n in range(done + 1, max_attempts + 1):
            proposal: FixProposal | None = None
            diff: str | None = None
            error: str | None = None
            try:
                result = None
                call_start = time.monotonic()
                try:
                    result = await llm_complete_with_info(
                        self.deps.llm,
                        build_prompt(event, context, previous_error, related or None,
                                     dependencies or None),
                    )
                finally:
                    def safe_number(value):
                        return (
                            value if isinstance(value, int) and not isinstance(value, bool)
                            and value >= 0 else "-"
                        )

                    model = result.model if result is not None else None
                    model = re.sub(r"[^A-Za-z0-9_.:/-]", "", model)[:96] if isinstance(model, str) else ""
                    finish = result.finish_reason if result is not None else None
                    finish = re.sub(r"[^A-Za-z0-9_.-]", "", finish)[:32] if isinstance(finish, str) else ""
                    max_output = result.max_output_tokens if result else None
                    if max_output is None:
                        try:
                            max_output = getattr(self.deps.llm, "max_output_tokens", None)
                        except Exception:
                            max_output = None
                    logger.info(
                        "llm job=%s attempt=%d model=%s finish_reason=%s in=%s out=%s "
                        "reasoning=%s max_out=%s ms=%s",
                        self.job_id, n, model or "-", finish or "-",
                        safe_number(result.input_tokens if result else None),
                        safe_number(result.output_tokens if result else None),
                        safe_number(result.reasoning_tokens if result else None),
                        safe_number(max_output),
                        safe_number(result.latency_ms if result else int((time.monotonic() - call_start) * 1000)),
                    )
                if not result.text.strip():
                    raise LLMEmptyResponse(result)
                proposal = parse_proposal(result.text)
                changed = await asyncio.to_thread(
                    apply_edits, worktree, proposal.edits, max_files, max_diff_lines
                )
                diff = await asyncio.to_thread(ws.diff, worktree)
                for rel in changed:
                    msg = await asyncio.to_thread(check_syntax, worktree / rel)
                    if msg:
                        raise _AttemptFailed(msg.replace(str(worktree / rel), rel, 1))
            except (ProposalError, PatchError, _AttemptFailed) as exc:
                error = str(exc)
                logger.info("job %s: attempt %d failed: %s", self.job_id, n, error[:200])
                await asyncio.to_thread(ws.reset, worktree)
            await self._record_attempt(n, proposal, diff, error)
            if error is None:
                assert proposal is not None
                return proposal, n
            previous_error = error
        return previous_error or "no attempts allowed"
