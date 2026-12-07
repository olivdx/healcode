import pytest

from emend.fixer.context import ContextPiece
from emend.fixer.related import (
    _AMBIGUOUS_CALL_NAMES,
    find_call_sites,
    render_related,
)


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


class _FakeWorkspace:
    def __init__(self, root, tracked):
        self.root = root
        self.tracked = tracked
        self.calls = []

    def grep(self, worktree, identifier, max_lines=200):
        self.calls.append((identifier, max_lines))
        result = []
        for rel in self.tracked:
            path = worktree / rel
            if not path.exists():
                continue
            for line_no, line in enumerate(path.read_text().splitlines(), 1):
                if identifier in line:
                    result.append((rel, line_no, line))
        return result[:max_lines]


def test_call_sites_drop_definitions_comments_and_failing_function(tmp_path):
    _write(
        tmp_path,
        "broken.py",
        "def target():\n    return target()\n\n\ndef other():\n    return target()\n",
    )
    _write(
        tmp_path,
        "caller.py",
        "# target()\n\ndef target():\n    pass\n\n/* target() */\nvalue = target()\n",
    )
    workspace = _FakeWorkspace(tmp_path, ["broken.py", "caller.py"])
    pieces = [ContextPiece("broken.py", 1, 2, "function", "target")]

    sites = find_call_sites(workspace, tmp_path, pieces, max_sites=5, max_per_file=2, max_chars=5000)

    assert [(site.rel, site.line) for site in sites] == [("caller.py", 7), ("broken.py", 6)]
    assert "value = target()" in render_related(sites, 5000)
    assert all(site.line not in {1, 3} for site in sites)


def test_call_sites_use_small_fixed_ambiguous_name_blacklist(tmp_path):
    _write(tmp_path, "app.py", "def main():\n    pass\n\nmain()\n")
    workspace = _FakeWorkspace(tmp_path, ["app.py"])
    pieces = [ContextPiece("app.py", 1, 2, "function", "main")]

    assert "main" in _AMBIGUOUS_CALL_NAMES
    assert find_call_sites(workspace, tmp_path, pieces, max_chars=5000) == []
    assert workspace.calls == []


def test_call_sites_guard_symlink_escape_and_bound_files(tmp_path):
    outside = tmp_path.parent / "outside-related.py"
    outside.write_text("target()\n", encoding="utf-8")
    _write(tmp_path, "caller.py", "target()\n" + "target()\n" + "target()\n")
    try:
        (tmp_path / "escape.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    workspace = _FakeWorkspace(tmp_path, ["escape.py", "caller.py"])
    pieces = [ContextPiece("caller.py", 20, 21, "function", "target")]

    sites = find_call_sites(workspace, tmp_path, pieces, max_sites=2, max_per_file=1, max_chars=5000)

    assert len(sites) == 1
    assert sites[0].rel == "caller.py"
    assert sites[0].line == 1


def test_related_render_respects_budget(tmp_path):
    _write(tmp_path, "caller.py", "target()\n")
    workspace = _FakeWorkspace(tmp_path, ["caller.py"])
    pieces = [ContextPiece("missing.py", 1, 3, "function", "target")]
    sites = find_call_sites(workspace, tmp_path, pieces, max_chars=30)
    assert sites == []
