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
