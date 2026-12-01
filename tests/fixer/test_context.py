from healcode.domain.error_event import Frame
from healcode.fixer.context import build_context


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _lines(n):
    return "".join(f"line{i}\n" for i in range(1, n + 1))


def test_context_includes_numbered_window_around_line(tmp_path):
    _write(tmp_path, "app.py", _lines(100))
    ctx = build_context(tmp_path, [Frame(filename="app.py", lineno=50)])
    assert ctx.startswith("### app.py (lines 10-90)")
    assert f"{50:>5}| line50" in ctx
    assert "line9\n" not in ctx and "line91" not in ctx


def test_context_clamps_none_lineno_and_merges_windows(tmp_path):
    _write(tmp_path, "a.py", _lines(200))
    _write(tmp_path, "b.py", _lines(200))
    ctx = build_context(tmp_path, [Frame(filename="b.py"), Frame(filename="a.py", lineno=10), Frame(filename="a.py", lineno=60)])
    assert "### a.py (lines 1-100)" in ctx
    assert ctx.count("### a.py") == 1
    assert "### b.py (lines 1-80)" in ctx
    assert ctx.index("### a.py") < ctx.index("### b.py")  # deepest first


def test_context_skips_denied_and_missing_files(tmp_path):
    _write(tmp_path, ".env", "SECRET=hunter2\n")
    _write(tmp_path, "ok.py", "x = 1\n")
    frames = [
        Frame(filename="ok.py", lineno=1),
        Frame(filename=".env", lineno=1),
        Frame(filename="../outside.py", lineno=1),
        Frame(filename="/etc/passwd", lineno=1),
        Frame(filename="missing.py", lineno=1),
    ]
    ctx = build_context(tmp_path, frames)
    assert "hunter2" not in ctx
    assert "### ok.py" in ctx
    assert ctx.count("###") == 1


def test_context_skips_binary_and_large_files(tmp_path):
    (tmp_path / "bin.py").write_bytes(b"\xff\xfe\x00bad")
    _write(tmp_path, "big.py", "x" * (1024 * 1024 + 1))
    assert build_context(tmp_path, [Frame(filename="bin.py", lineno=1), Frame(filename="big.py", lineno=1)]) == ""


def test_context_respects_max_chars(tmp_path):
    _write(tmp_path, "a.py", _lines(30))
    _write(tmp_path, "b.py", _lines(30))
    frames = [Frame(filename="a.py", lineno=5), Frame(filename="b.py", lineno=5)]
    full = build_context(tmp_path, frames)
    one = build_context(tmp_path, frames, max_chars=len(full) - 1)
    assert "### b.py" in one and "### a.py" not in one
    assert build_context(tmp_path, frames, max_chars=10) == ""


def test_context_form_feed_does_not_shift_line_numbers(tmp_path):
    (tmp_path / "f.py").write_bytes(b"a\r\nb\x0cc\nd\n")
    ctx = build_context(tmp_path, [Frame(filename="f.py", lineno=3)])
    assert f"{2:>5}| b\x0cc\n" in ctx and f"{3:>5}| d\n" in ctx and "(lines 1-3)" in ctx


def test_context_same_file_via_different_spellings_is_one_block(tmp_path):
    _write(tmp_path, "g.py", _lines(300))
    _write(tmp_path, "sub/x.py", "x\n")
    ctx = build_context(tmp_path, [Frame(filename="g.py", lineno=250), Frame(filename="sub/../g.py", lineno=10)])
    assert ctx.count("### g.py") == 2  # two disjoint windows, one file key
    ctx2 = build_context(tmp_path, [Frame(filename="g.py", lineno=20), Frame(filename="sub/../g.py", lineno=30)])
    assert ctx2.count("### g.py") == 1


def test_context_skips_frame_with_nul_byte(tmp_path):
    _write(tmp_path, "app.py", _lines(5))
    frames = [Frame(filename="app.py", lineno=2), Frame(filename="bad\x00.py", lineno=1)]
    ctx = build_context(tmp_path, frames)
    assert "### app.py" in ctx
    assert "bad" not in ctx


def test_context_skips_lockfile_and_github_frames(tmp_path):
    _write(tmp_path, "poetry.lock", _lines(5))
    _write(tmp_path, ".github/CODEOWNERS", _lines(5))
    frames = [Frame(filename="poetry.lock", lineno=1), Frame(filename=".github/CODEOWNERS", lineno=1)]
    assert build_context(tmp_path, frames) == ""
