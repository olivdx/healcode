"""Bare mirror + per-job worktree management through the git CLI.

The auth header is only ever passed as a per-command ``-c http.extraHeader=...``
and is never written to disk, to ``.git/config`` or into error messages.
"""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

_TIMEOUT = 120
_BOT_NAME = "healcode[bot]"
_BOT_EMAIL = "healcode-bot@users.noreply.github.com"
_FETCH_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"


class GitError(Exception):
    """A git command failed. The message never contains the auth header."""


class BaseBranchNotFound(GitError):
    def __init__(self, base_branch: str) -> None:
        super().__init__(f"base branch not found: {base_branch}")
        self.base_branch = base_branch


class GitWorkspace:
    def __init__(self, root: Path, remote_url: str, auth_header: str | None) -> None:
        self.root = Path(root)
        self.remote_url = remote_url
        self.auth_header = auth_header
        digest = hashlib.sha1(remote_url.encode()).hexdigest()[:16]
        self.mirror = self.root / "mirrors" / f"{digest}.git"

    # -- internals ---------------------------------------------------------

    def _secrets(self) -> list[str]:
        if not self.auth_header:
            return []
        secrets = [self.auth_header]
        token = self.auth_header.rsplit(None, 1)[-1]
        if token and token != self.auth_header:
            secrets.append(token)
        return secrets

    def _redact(self, text: str) -> str:
        for secret in self._secrets():
            text = text.replace(secret, "***")
        return text

    def _git(self, *args: str, auth: bool = False, identity: bool = False) -> str:
        cmd = ["git", "-c", "core.autocrlf=false"]
        if identity:
            cmd += [
                "-c", f"user.name={_BOT_NAME}",
                "-c", f"user.email={_BOT_EMAIL}",
                "-c", "commit.gpgsign=false",
            ]
        if auth and self.auth_header:
            cmd += ["-c", f"http.extraHeader={self.auth_header}"]
        cmd += list(args)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
        try:
            result = subprocess.run(
                cmd, check=True, capture_output=True, timeout=_TIMEOUT, env=env
            )
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode("utf-8", "replace").strip()
            message = f"git {args[0] if args[0] != '-C' else args[2]} failed: {stderr}"
        except subprocess.TimeoutExpired:
            message = f"git {args[0] if args[0] != '-C' else args[2]} timed out"
        else:
            return result.stdout.decode("utf-8", "replace")
        raise GitError(self._redact(message)) from None

    def _worktree_path(self, job_id: UUID) -> Path:
        return self.root / "worktrees" / job_id.hex

    # -- public API --------------------------------------------------------

    def ensure_mirror(self) -> None:
        if not self.mirror.exists():
            self.mirror.parent.mkdir(parents=True, exist_ok=True)
            self._git("init", "--bare", str(self.mirror))
            self._git("-C", str(self.mirror), "remote", "add", "origin", self.remote_url)
        self._git(
            "-C", str(self.mirror), "fetch", "--prune", "--no-tags", "origin",
            _FETCH_REFSPEC, auth=True,
        )

    def add_worktree(self, job_id: UUID, base_branch: str, branch: str) -> tuple[Path, str]:
        ref = f"refs/remotes/origin/{base_branch}"
        try:
            base_sha = self._git(
                "-C", str(self.mirror), "rev-parse", "--verify", "--quiet", ref
            ).strip()
        except GitError:
            raise BaseBranchNotFound(base_branch) from None
        path = self._worktree_path(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git(
            "-C", str(self.mirror), "worktree", "add", "--no-track", "-b", branch,
            str(path), ref,
        )
        return path, base_sha

    def reset(self, worktree: Path) -> None:
        self._git("-C", str(worktree), "checkout", "HEAD", "--", ".")
        self._git("-C", str(worktree), "clean", "-fd")

    def diff(self, worktree: Path) -> str:
        # intent-to-add so new files show up in the diff
        self._git("-C", str(worktree), "add", "-A", "-N")
        return self._git("-C", str(worktree), "diff", "HEAD")

    def commit_all(self, worktree: Path, message: str) -> str:
        self._git("-C", str(worktree), "add", "-A")
        if not self._git("-C", str(worktree), "status", "--porcelain").strip():
            raise GitError("nothing to commit")
        self._git("-C", str(worktree), "commit", "-m", message, identity=True)
        return self._git("-C", str(worktree), "rev-parse", "HEAD").strip()

    def push(self, worktree: Path, branch: str) -> None:
        self._git(
            "-C", str(worktree), "push", "origin",
            f"refs/heads/{branch}:refs/heads/{branch}", auth=True,
        )

    def remove_worktree(self, job_id: UUID) -> None:
        path = self._worktree_path(job_id)
        if self.mirror.exists():
            if path.exists():
                try:
                    self._git("-C", str(self.mirror), "worktree", "remove", "--force", str(path))
                except GitError:
                    pass
            self._git("-C", str(self.mirror), "worktree", "prune")
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
