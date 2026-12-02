import os

import pytest

from healcode.fixer.patch import Edit, PatchError, apply_edits


def _w(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return p


def _apply(root, edits, max_files=5, max_diff_lines=100):
    return apply_edits(root, edits, max_files, max_diff_lines)


def test_apply_unique_match(tmp_path):
    _w(tmp_path, "a.py", "x = 1\ny = 2\n")
    changed = _apply(tmp_path, [Edit(path="a.py", search="x = 1", replace="x = 3")])
    assert changed == ["a.py"]
    assert (tmp_path / "a.py").read_text() == "x = 3\ny = 2\n"


def test_search_not_found_raises(tmp_path):
    _w(tmp_path, "a.py", "x = 1\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="zzz", replace="q")])


def test_multiple_matches_raises(tmp_path):
    _w(tmp_path, "a.py", "x = 1\nx = 1\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="x = 1", replace="x = 2")])


def test_path_escape_raises(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _w(tmp_path, "outside.py", "a\n")
    with pytest.raises(PatchError):
        _apply(root, [Edit(path="../outside.py", search="a", replace="b")])
    with pytest.raises(PatchError):
        _apply(root, [Edit(path="/etc/passwd", search="a", replace="b")])


def test_denied_path_raises(tmp_path):
    _w(tmp_path, ".env", "A=1\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path=".env", search="A=1", replace="A=2")])
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path=".github/workflows/ci.yml", search="", replace="x")])


def test_root_and_directory_rejected(tmp_path):
    (tmp_path / "d").mkdir()
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="", search="", replace="x")])
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="d", search="", replace="x")])


def test_too_many_files_raises(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    _w(tmp_path, "b.py", "b\n")
    edits = [
        Edit(path="a.py", search="a", replace="A"),
        Edit(path="b.py", search="b", replace="B"),
    ]
    with pytest.raises(PatchError):
        _apply(tmp_path, edits, max_files=1)
    assert (tmp_path / "a.py").read_text() == "a\n"


def test_same_file_counts_once(tmp_path):
    _w(tmp_path, "a.py", "a\nb\n")
    edits = [
        Edit(path="a.py", search="a", replace="A"),
        Edit(path="a.py", search="b", replace="B"),
    ]
    assert _apply(tmp_path, edits, max_files=1) == ["a.py"]
    assert (tmp_path / "a.py").read_text() == "A\nB\n"


def test_too_many_diff_lines_raises(tmp_path):
    _w(tmp_path, "a.py", "a\nb\nc\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="a\nb\nc\n", replace="1\n2\n3\n")], max_diff_lines=5)
    assert (tmp_path / "a.py").read_text() == "a\nb\nc\n"


def test_diff_lines_within_limit(tmp_path):
    _w(tmp_path, "a.py", "a\nb\n")
    _apply(tmp_path, [Edit(path="a.py", search="a", replace="z")], max_diff_lines=2)


def test_no_partial_write_on_error(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    _w(tmp_path, "b.py", "b\n")
    edits = [
        Edit(path="a.py", search="a", replace="A"),
        Edit(path="b.py", search="nope", replace="B"),
    ]
    with pytest.raises(PatchError):
        _apply(tmp_path, edits)
    assert (tmp_path / "a.py").read_text() == "a\n"


def test_preserves_crlf(tmp_path):
    _w(tmp_path, "a.txt", "one\r\ntwo\r\nthree\r\n")
    _apply(tmp_path, [Edit(path="a.txt", search="two", replace="TWO")])
    assert (tmp_path / "a.txt").read_bytes() == b"one\r\nTWO\r\nthree\r\n"


def test_create_new_file_with_empty_search(tmp_path):
    changed = _apply(tmp_path, [Edit(path="pkg/sub/new.py", search="", replace="x = 1\n")])
    assert changed == ["pkg/sub/new.py"]
    assert (tmp_path / "pkg/sub/new.py").read_bytes() == b"x = 1\n"


def test_create_existing_file_raises(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="", replace="x")])


def test_noop_edit_raises(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="a", replace="a")])


def test_nul_rejected(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.py", search="a", replace="b\x00")])


def test_non_utf8_rejected(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"\xff\xfe a")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.bin", search="a", replace="b")])


def test_missing_file_raises(tmp_path):
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="nope.py", search="a", replace="b")])


def test_symlink_rejected(tmp_path):
    _w(tmp_path, "real.py", "a\n")
    try:
        os.symlink(tmp_path / "real.py", tmp_path / "link.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="link.py", search="a", replace="b")])


def test_sequential_edits_same_file(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    edits = [
        Edit(path="a.py", search="a", replace="b"),
        Edit(path="a.py", search="b", replace="c"),
    ]
    _apply(tmp_path, edits)
    assert (tmp_path / "a.py").read_text() == "c\n"


def test_diff_counts_plusplus_added(tmp_path):
    _w(tmp_path, "a.js", "x\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.js", search="x\n", replace="++i;\n" * 500)], max_diff_lines=5)


def test_diff_counts_minusminus_removed(tmp_path):
    _w(tmp_path, "a.sql", "-- comment\n" * 500)
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="a.sql", search="-- comment\n" * 500, replace="x\n")], max_diff_lines=5)


def test_diff_counts_plusplus_new_file(tmp_path):
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="n.txt", search="", replace="++\n" * 500)], max_diff_lines=5)


def test_new_file_under_existing_file_raises_no_write(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    _w(tmp_path, "f", "file\n")
    edits = [
        Edit(path="a.py", search="a", replace="A"),
        Edit(path="f/new.py", search="", replace="x\n"),
    ]
    with pytest.raises(PatchError):
        _apply(tmp_path, edits)
    assert (tmp_path / "a.py").read_text() == "a\n"


def test_new_path_prefix_conflict_raises_no_write(tmp_path):
    _w(tmp_path, "a.py", "a\n")
    edits = [
        Edit(path="a.py", search="a", replace="A"),
        Edit(path="pkg", search="", replace="x\n"),
        Edit(path="pkg/x.py", search="", replace="y\n"),
    ]
    with pytest.raises(PatchError):
        _apply(tmp_path, edits)
    assert (tmp_path / "a.py").read_text() == "a\n"
    assert not (tmp_path / "pkg").exists()


def test_dotdot_through_symlink_rejected(tmp_path):
    _w(tmp_path, "real.py", "a\n")
    try:
        os.symlink(tmp_path / "real.py", tmp_path / "link.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path="nonexist/../link.py", search="a", replace="b")])
    assert (tmp_path / "real.py").read_text() == "a\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_existing_mode_preserved(tmp_path):
    p = _w(tmp_path, "run.sh", "echo a\n")
    p.chmod(0o755)
    _apply(tmp_path, [Edit(path="run.sh", search="a", replace="b")])
    assert (p.stat().st_mode & 0o777) == 0o755


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_new_file_not_0600(tmp_path):
    _apply(tmp_path, [Edit(path="n.py", search="", replace="x\n")])
    mode = (tmp_path / "n.py").stat().st_mode & 0o777
    assert mode != 0o600 and mode & 0o044


def test_lf_search_matches_crlf_file_and_keeps_crlf(tmp_path):
    _w(tmp_path, "a.py", "def f():\r\n    return 1 / 0\r\n\r\nx = 2\r\n")
    edits = [
        Edit(
            path="a.py",
            search="def f():\n    return 1 / 0\n",
            replace="def f():\n    # fixed\n    return 0\n",
        )
    ]
    _apply(tmp_path, edits)
    data = (tmp_path / "a.py").read_bytes()
    assert data == b"def f():\r\n    # fixed\r\n    return 0\r\n\r\nx = 2\r\n"
    assert b"\n" not in data.replace(b"\r\n", b"")


def test_crlf_search_on_crlf_file_not_doubled(tmp_path):
    _w(tmp_path, "a.py", "a = 1\r\nb = 2\r\n")
    _apply(tmp_path, [Edit(path="a.py", search="a = 1\r\n", replace="a = 3\r\n")])
    assert (tmp_path / "a.py").read_bytes() == b"a = 3\r\nb = 2\r\n"


def test_lf_search_on_mixed_line_endings_file(tmp_path):
    _w(tmp_path, "a.py", "# header\r\ndef f():\n    return 1 / 0\n")
    _apply(tmp_path, [Edit(path="a.py", search="    return 1 / 0\n", replace="    return 0\n")])
    assert (tmp_path / "a.py").read_bytes() == b"# header\r\ndef f():\n    return 0\n"


@pytest.mark.parametrize("path", ["a\x00.py", "src/\x00/x.py"])
def test_nul_byte_in_path_is_patch_error(tmp_path, path):
    # On Linux Path.resolve raises ValueError for NUL; it must surface as PatchError
    # (a failed attempt), never as an unexpected crash of the job.
    _w(tmp_path, "a.py", "x = 1\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path=path, search="x = 1", replace="x = 2")])


@pytest.mark.parametrize("path", ["poetry.lock", ".github/CODEOWNERS", "web/yarn.lock"])
def test_lockfiles_and_github_tree_cannot_be_edited(tmp_path, path):
    _w(tmp_path, path, "x = 1\n")
    with pytest.raises(PatchError):
        _apply(tmp_path, [Edit(path=path, search="x = 1", replace="x = 2")])
