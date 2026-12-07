"""Bare mirror + per-job worktree management through the git CLI.

The auth header is only ever passed through the subprocess environment
(GIT_CONFIG_COUNT/KEY/VALUE, scoped to the remote's origin); it is never put in
argv, written to disk, to ``.git/config`` or into error messages.
"""

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import portalocker

_TIMEOUT = 120  # local git operations
_NETWORK_TIMEOUT = 900  # fetch/push against the remote (large repos, slow links)
# Waiters for the mirror lock must outlast a holder's longest network operation.
_LOCK_TIMEOUT = _NETWORK_TIMEOUT + 60
_BOT_NAME = "emend[bot]"
_BOT_EMAIL = "emend-bot@users.noreply.github.com"
_BRANCH_PREFIX = "emend/"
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

    def _auth_config_key(self) -> str | None:
        """Per-origin config key so the header is only sent to the remote's host."""
        parsed = urlparse(self.remote_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        return f"http.{parsed.scheme}://{host}{port}/.extraHeader"

    def _env(self, auth: bool) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GIT_TRACE", "GIT_CONFIG"))
        }
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        key = self._auth_config_key()
        if auth and self.auth_header and key:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = key
            env["GIT_CONFIG_VALUE_0"] = self.auth_header
        return env

    def _git(
        self,
        *args: str,
        auth: bool = False,
        identity: bool = False,
        allowed_returncodes: tuple[int, ...] = (),
    ) -> str:
        cmd = ["git", "-c", "core.autocrlf=false"]
        if identity:
            cmd += [
                "-c", f"user.name={_BOT_NAME}",
                "-c", f"user.email={_BOT_EMAIL}",
                "-c", "commit.gpgsign=false",
            ]
        cmd += list(args)
        sub = args[2] if args[0] == "-C" else args[0]
        try:
            result = subprocess.run(
                cmd, check=not allowed_returncodes, capture_output=True,
                # Only remote operations carry auth, so auth == network here.
                timeout=_NETWORK_TIMEOUT if auth else _TIMEOUT,
                env=self._env(auth),
            )
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode("utf-8", "replace").strip()
            message = f"git {sub} failed: {stderr}"
        except subprocess.TimeoutExpired:
            message = f"git {sub} timed out"
        else:
            if result.returncode == 0 or result.returncode in allowed_returncodes:
                return result.stdout.decode("utf-8", "replace")
            stderr = result.stderr.decode("utf-8", "replace").strip()
            message = f"git {sub} failed: {stderr}"
        raise GitError(self._redact(message)) from None

    def _lock(self) -> portalocker.Lock:
        self.mirror.parent.mkdir(parents=True, exist_ok=True)
        return portalocker.Lock(
            str(self.mirror.with_suffix(".lock")), timeout=_LOCK_TIMEOUT
        )

    def _worktree_path(self, job_id: UUID) -> Path:
        return self.root / "worktrees" / job_id.hex

    # -- public API --------------------------------------------------------

    def ensure_mirror(self) -> None:
        with self._lock():
            m = str(self.mirror)
            if not (self.mirror / "HEAD").exists():
                self._git("init", "--bare", m)
            try:
                current = self._git("-C", m, "remote", "get-url", "origin").strip()
            except GitError:
                self._git("-C", m, "remote", "add", "origin", self.remote_url)
            else:
                if current != self.remote_url:
                    self._git("-C", m, "remote", "set-url", "origin", self.remote_url)
            self._git(
                "-C", m, "fetch", "--prune", "--no-tags", "origin",
                _FETCH_REFSPEC, auth=True,
            )

    def add_worktree(self, job_id: UUID, base_branch: str, branch: str) -> tuple[Path, str]:
        m = str(self.mirror)
        try:
            self._git("check-ref-format", "--branch", base_branch)
            base_sha = self._git(
                "-C", m, "rev-parse", "--verify", "--quiet",
                f"refs/remotes/origin/{base_branch}^{{commit}}",
            ).strip()
        except GitError:
            raise BaseBranchNotFound(base_branch) from None
        path = self._worktree_path(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock():
            self._git("-C", m, "worktree", "prune")
            self._git(
                "-C", m, "worktree", "add", "--no-track", "-B", branch,
                str(path), f"refs/remotes/origin/{base_branch}",
            )
        return path, base_sha

    def reset(self, worktree: Path) -> None:
        self._git("-C", str(worktree), "reset", "-q", "--hard", "HEAD")
        self._git("-C", str(worktree), "clean", "-fd")

    def diff(self, worktree: Path) -> str:
        # intent-to-add so new files show up in the diff
        self._git("-C", str(worktree), "add", "-A", "-N")
        return self._git("-C", str(worktree), "diff", "HEAD")

    def grep(
        self, worktree: Path, identifier: str, max_lines: int = 200
    ) -> list[tuple[str, int, str]]:
        """Find tracked text lines containing one safe identifier.

        The identifier is passed as a literal argument to ``git grep``; callers cannot
        turn this helper into a pattern or an option.  Exit status 1 means no matches.
        """
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier):
            raise ValueError("grep identifier must be a simple identifier")
        if max_lines <= 0:
            return []
        output = self._git(
            "-C", str(worktree), "grep", "-z", "-n", "-I", "-F", "-w", "--no-color",
            f"--max-count={max_lines}",
            "-e", identifier, "--", ".", allowed_returncodes=(1,),
        )
        matches: list[tuple[str, int, str]] = []
        cursor = 0
        while cursor < len(output):
            path_end = output.find("\0", cursor)
            line_end = output.find("\0", path_end + 1) if path_end >= 0 else -1
            text_end = output.find("\n", line_end + 1) if line_end >= 0 else -1
            if path_end < 0 or line_end < 0 or text_end < 0:
                raise GitError("git grep returned malformed output")
            line_number = output[path_end + 1:line_end]
            if not line_number.isascii() or not line_number.isdecimal():
                raise GitError("git grep returned malformed output")
            matches.append((output[cursor:path_end], int(line_number),
                            output[line_end + 1:text_end]))
            if len(matches) >= max_lines:
                break
            cursor = text_end + 1
        return matches

    def commit_all(self, worktree: Path, message: str) -> str:
        self._git("-C", str(worktree), "add", "-A")
        if not self._git("-C", str(worktree), "status", "--porcelain").strip():
            raise GitError("nothing to commit")
        self._git("-C", str(worktree), "commit", "-m", message, identity=True)
        return self._git("-C", str(worktree), "rev-parse", "HEAD").strip()

    def push(self, worktree: Path, branch: str) -> None:
        if not branch.startswith(_BRANCH_PREFIX):
            raise GitError(f"refusing to push branch outside {_BRANCH_PREFIX}*: {branch}")
        self._git("check-ref-format", "--branch", branch)
        self._git(
            "-C", str(worktree), "push", "origin",
            f"refs/heads/{branch}:refs/heads/{branch}", auth=True,
        )

    def remove_worktree(self, job_id: UUID) -> None:
        path = self._worktree_path(job_id)
        m = str(self.mirror)
        with self._lock():
            branch = ""
            if path.exists():
                try:
                    branch = self._git("-C", str(path), "branch", "--show-current").strip()
                except GitError:
                    pass
            if self.mirror.exists():
                if path.exists():
                    try:
                        self._git("-C", m, "worktree", "remove", "--force", str(path))
                    except GitError:
                        pass
                self._git("-C", m, "worktree", "prune")
                if branch:
                    try:
                        self._git("-C", m, "branch", "-D", branch)
                    except GitError:
                        pass
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
