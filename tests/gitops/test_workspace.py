import os
import subprocess
import uuid

import pytest

from emend.gitops.workspace import BaseBranchNotFound, GitError, GitWorkspace
from emend.fixer.context import ContextPiece
from emend.fixer.related import find_call_sites


def _git(*args, cwd=None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def ws(tmp_path, remote_repo):
    w = GitWorkspace(tmp_path / "ws", remote_repo, None)
    w.ensure_mirror()
    return w


def test_add_worktree_creates_branch_from_base(ws, remote_repo_path):
    path, base_sha = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-1")
    main_sha = _git("rev-parse", "refs/heads/main", cwd=remote_repo_path)
    assert base_sha == main_sha
    assert _git("rev-parse", "HEAD", cwd=path) == main_sha
    assert _git("branch", "--show-current", cwd=path) == "emend/fix-1"
    # idempotent mirror refresh
    ws.ensure_mirror()


def test_add_worktree_missing_base_raises(ws):
    with pytest.raises(BaseBranchNotFound):
        ws.add_worktree(uuid.uuid4(), "nope", "emend/x")


def test_commit_and_push_creates_remote_branch(ws, remote_repo_path):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-2")
    (path / "app.py").write_text("def total(xs):\n    return sum(xs)\n", newline="\n")
    d = ws.diff(path)
    assert "-    return sum(xs) / 0" in d
    assert "+    return sum(xs)" in d
    sha = ws.commit_all(path, "fix: total")
    assert len(sha) == 40
    ws.push(path, "emend/fix-2")
    out = _git("ls-remote", "--heads", str(remote_repo_path), "emend/fix-2")
    assert out.split()[0] == sha
    assert "emend[bot]" in _git("log", "-1", "--format=%an <%ae>", cwd=path)


def test_commit_nothing_raises(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-3")
    with pytest.raises(GitError, match="nothing to commit"):
        ws.commit_all(path, "noop")


def test_grep_returns_bounded_literal_tracked_matches(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/grep")
    matches = ws.grep(path, "sum", max_lines=1)
    assert matches == [("app.py", 2, "    return sum(xs) / 0")]
    assert ws.grep(path, "not_present", max_lines=1) == []


@pytest.mark.skipif(os.name != "posix", reason="colon and newline filenames require POSIX")
def test_grep_handles_colons_unicode_and_newlines_in_real_repo(tmp_path):
    repo = tmp_path / "grep-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    files = {
        "broken.py": "def target():\n    pass\n",
        "caller.py": 'stamp = "12:45"; target()\ndata[1:3]; target()\nvalue = ":12:"; target()\n',
        "name with spaces.py": "target()\n",
        "a:colon.py": "target()\n",
        "école.py": "target()\n",
        "line\nbreak.py": "target()\n",
    }
    for name, source in files.items():
        (repo / name).write_text(source, encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "--", "."], check=True)
    ws = GitWorkspace(tmp_path / "unused", str(repo), None)

    found = ws.grep(repo, "target", max_lines=20)
    assert ws.grep(repo, "target", max_lines=20) == found
    assert ws.grep(repo, "target", max_lines=2) == found[:2]
    assert len(found) == 8
    assert ("caller.py", 1, 'stamp = "12:45"; target()') in found
    assert ("caller.py", 2, "data[1:3]; target()") in found
    assert ("caller.py", 3, 'value = ":12:"; target()') in found
    for name in ("name with spaces.py", "a:colon.py", "école.py", "line\nbreak.py"):
        assert (name, 1, "target()") in found
    sites = find_call_sites(
        ws, repo, [ContextPiece("broken.py", 1, 2, "function", "target")],
        max_sites=10, max_per_file=10,
    )
    caller_sites = [site for site in sites if site.rel == "caller.py"]
    assert len(caller_sites) == 1  # Nearby matches are merged into one context window.
    assert all(source in caller_sites[0].lines for source in files["caller.py"].splitlines())


@pytest.mark.parametrize("identifier", ["", "a-b", "a b", "--all", "a;git status"])
def test_grep_rejects_non_identifiers(ws, identifier):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/grep-invalid")
    with pytest.raises(ValueError):
        ws.grep(path, identifier)


def test_auth_header_not_persisted(tmp_path, remote_repo):
    root = tmp_path / "ws"
    w = GitWorkspace(root, remote_repo, "Authorization: Basic SECRETTOKEN")
    w.ensure_mirror()
    path, _ = w.add_worktree(uuid.uuid4(), "main", "emend/fix-4")
    (path / "app.py").write_text("x = 1\n")
    w.commit_all(path, "c")
    w.push(path, "emend/fix-4")
    w.ensure_mirror()
    for f in root.rglob("*"):
        if f.is_file():
            assert b"SECRETTOKEN" not in f.read_bytes(), f


def test_git_error_message_redacts_auth_header(tmp_path):
    w = GitWorkspace(
        tmp_path / "ws", (tmp_path / "missing.git").as_uri(), "Authorization: Basic SECRETTOKEN"
    )
    with pytest.raises(GitError) as ei:
        w.ensure_mirror()
    assert "SECRETTOKEN" not in str(ei.value)
    assert "SECRETTOKEN" not in repr(ei.value.args)
    assert "fetch" in str(ei.value)
    assert ei.value.__cause__ is None


def test_reset_discards_changes(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-5")
    (path / "app.py").write_text("changed\n")
    (path / "junk.txt").write_text("junk\n")
    ws.reset(path)
    assert "sum(xs) / 0" in (path / "app.py").read_text()
    assert not (path / "junk.txt").exists()
    assert ws.diff(path) == ""


def test_remove_worktree_idempotent(ws):
    jid = uuid.uuid4()
    path, _ = ws.add_worktree(jid, "main", "emend/fix-6")
    ws.remove_worktree(jid)
    assert not path.exists()
    ws.remove_worktree(jid)


def test_reset_after_diff_removes_new_files(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-7")
    (path / "new.py").write_text("x = 1\n")
    assert "new.py" in ws.diff(path)
    ws.reset(path)
    assert not (path / "new.py").exists()
    assert ws.diff(path) == ""


def test_push_refuses_base_and_bad_branch(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "emend/fix-8")
    with pytest.raises(GitError):
        ws.push(path, "main")
    with pytest.raises(GitError):
        ws.push(path, "emend/bad..name")


def test_readd_same_branch_and_branch_deleted_on_remove(ws):
    jid = uuid.uuid4()
    ws.add_worktree(jid, "main", "emend/fix-9")
    ws.remove_worktree(jid)
    assert _git("-C", str(ws.mirror), "branch", "--list", "emend/fix-9") == ""
    path, _ = ws.add_worktree(jid, "main", "emend/fix-9")
    assert path.exists()


def test_ensure_mirror_repairs_missing_origin_and_wrong_url(tmp_path, remote_repo):
    w = GitWorkspace(tmp_path / "ws", remote_repo, None)
    w.mirror.parent.mkdir(parents=True)
    _git("init", "--bare", str(w.mirror))
    w.ensure_mirror()
    assert _git("-C", str(w.mirror), "remote", "get-url", "origin") == remote_repo
    _git("-C", str(w.mirror), "remote", "set-url", "origin", "file:///nonexistent")
    w.ensure_mirror()
    assert _git("-C", str(w.mirror), "remote", "get-url", "origin") == remote_repo


@pytest.mark.parametrize("base", ["main~0", "main:app.py", "main^", "main@{1}", ""])
def test_invalid_base_branch_raises(ws, base):
    with pytest.raises(BaseBranchNotFound):
        ws.add_worktree(uuid.uuid4(), base, "emend/x")


@pytest.mark.parametrize("var", ["GIT_TRACE", "GIT_TRACE2_EVENT", "GIT_TRACE_CURL"])
def test_host_git_trace_does_not_receive_header(tmp_path, monkeypatch, var):
    trace = tmp_path / "trace.log"
    monkeypatch.setenv(var, str(trace))
    w = GitWorkspace(
        tmp_path / "ws", "https://127.0.0.1:9/x.git", "Authorization: Basic SECRETTOKEN"
    )
    with pytest.raises(GitError) as ei:
        w.ensure_mirror()
    assert "SECRETTOKEN" not in str(ei.value)
    assert not trace.exists() or b"SECRETTOKEN" not in trace.read_bytes()


def test_network_ops_get_long_timeout_local_ops_short(tmp_path, monkeypatch):
    import emend.gitops.workspace as ws_mod

    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw["timeout"]))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(ws_mod.subprocess, "run", fake_run)
    w = GitWorkspace(tmp_path / "ws", "https://github.com/o/r.git", "AUTHORIZATION: basic x")
    w._git("-C", "m", "fetch", "origin", auth=True)
    w._git("-C", "wt", "push", "origin", "x", auth=True)
    w._git("-C", "wt", "status")
    w._git("-C", "m", "worktree", "prune")
    timeouts = {cmd[cmd.index("-C") + 2]: t for cmd, t in calls}
    assert timeouts["fetch"] == timeouts["push"] == ws_mod._NETWORK_TIMEOUT >= 900
    assert timeouts["status"] == timeouts["worktree"] == ws_mod._TIMEOUT == 120
    assert ws_mod._LOCK_TIMEOUT > ws_mod._NETWORK_TIMEOUT
