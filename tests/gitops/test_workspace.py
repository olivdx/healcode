import subprocess
import uuid

import pytest

from healcode.gitops.workspace import BaseBranchNotFound, GitError, GitWorkspace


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
    path, base_sha = ws.add_worktree(uuid.uuid4(), "main", "healcode/fix-1")
    main_sha = _git("rev-parse", "refs/heads/main", cwd=remote_repo_path)
    assert base_sha == main_sha
    assert _git("rev-parse", "HEAD", cwd=path) == main_sha
    assert _git("branch", "--show-current", cwd=path) == "healcode/fix-1"
    # idempotent mirror refresh
    ws.ensure_mirror()


def test_add_worktree_missing_base_raises(ws):
    with pytest.raises(BaseBranchNotFound):
        ws.add_worktree(uuid.uuid4(), "nope", "healcode/x")


def test_commit_and_push_creates_remote_branch(ws, remote_repo_path):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "healcode/fix-2")
    (path / "app.py").write_text("def total(xs):\n    return sum(xs)\n", newline="\n")
    assert "sum(xs)\n" in ws.diff(path) or "sum(xs)" in ws.diff(path)
    sha = ws.commit_all(path, "fix: total")
    assert len(sha) == 40
    ws.push(path, "healcode/fix-2")
    out = _git("ls-remote", "--heads", str(remote_repo_path), "healcode/fix-2")
    assert out.split()[0] == sha
    assert "healcode[bot]" in _git("log", "-1", "--format=%an <%ae>", cwd=path)


def test_commit_nothing_raises(ws):
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "healcode/fix-3")
    with pytest.raises(GitError, match="nothing to commit"):
        ws.commit_all(path, "noop")


def test_auth_header_not_persisted(tmp_path, remote_repo):
    root = tmp_path / "ws"
    w = GitWorkspace(root, remote_repo, "Authorization: Basic SECRETTOKEN")
    w.ensure_mirror()
    path, _ = w.add_worktree(uuid.uuid4(), "main", "healcode/fix-4")
    (path / "app.py").write_text("x = 1\n")
    w.commit_all(path, "c")
    w.push(path, "healcode/fix-4")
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
    path, _ = ws.add_worktree(uuid.uuid4(), "main", "healcode/fix-5")
    (path / "app.py").write_text("changed\n")
    (path / "junk.txt").write_text("junk\n")
    ws.reset(path)
    assert "sum(xs) / 0" in (path / "app.py").read_text()
    assert not (path / "junk.txt").exists()
    assert ws.diff(path) == ""


def test_remove_worktree_idempotent(ws):
    jid = uuid.uuid4()
    path, _ = ws.add_worktree(jid, "main", "healcode/fix-6")
    ws.remove_worktree(jid)
    assert not path.exists()
    ws.remove_worktree(jid)
