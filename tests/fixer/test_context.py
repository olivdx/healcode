from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from emend.domain.error_event import Frame
from emend.fixer.context import (
    ContextPiece,
    build_context,
    build_context_ex,
    build_context_with_analyzer,
)


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _lines(n):
    return "".join(f"line{i}\n" for i in range(1, n + 1))


class _FakeAnalyzer:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def analyze_function_at_line(self, file_content, file_path, target_line):
        self.calls.append((file_content, file_path, target_line))
        if self.error is not None:
            raise self.error
        return self.result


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


def test_context_with_analyzer_uses_exact_function_range(tmp_path):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(SimpleNamespace(start_line=45, end_line=50))

    ctx = build_context_with_analyzer(
        tmp_path, [Frame(filename="app.py", lineno=47)], analyzer
    )

    assert ctx.startswith("### app.py (lines 45-50)")
    assert "line44" not in ctx and "line51" not in ctx
    assert analyzer.calls[0][1:] == ("app.py", 47)
    assert analyzer.calls[0][0] == _lines(200).rstrip("\n")


def test_structured_context_records_function_piece(tmp_path):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(SimpleNamespace(start_line=45, end_line=50, name="target"))

    result = build_context_ex(tmp_path, [Frame(filename="app.py", lineno=47)], analyzer)

    assert result.text.startswith("### app.py (lines 45-50)")
    assert result.pieces == [ContextPiece("app.py", 45, 50, "function", "target")]


@pytest.mark.parametrize(
    "result",
    [
        None,
        SimpleNamespace(start_line=0, end_line=10),
        SimpleNamespace(start_line=10, end_line=201),
        SimpleNamespace(start_line=60, end_line=70),
        SimpleNamespace(start_line=1, end_line=151),
    ],
)
def test_context_with_analyzer_invalid_range_uses_window(tmp_path, result):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(result)

    ctx = build_context_with_analyzer(
        tmp_path, [Frame(filename="app.py", lineno=50)], analyzer
    )

    assert ctx.startswith("### app.py (lines 10-90)")


def test_context_with_analyzer_failure_uses_window(tmp_path):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(error=RuntimeError("parser failed"))

    ctx = build_context_with_analyzer(
        tmp_path, [Frame(filename="app.py", lineno=50)], analyzer
    )

    assert ctx.startswith("### app.py (lines 10-90)")


def test_context_with_analyzer_none_lineno_uses_head(tmp_path):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(SimpleNamespace(start_line=1, end_line=2))

    ctx = build_context_with_analyzer(tmp_path, [Frame(filename="app.py")], analyzer)

    assert ctx.startswith("### app.py (lines 1-80)")
    assert analyzer.calls == []


def test_context_with_analyzer_merges_same_function_ranges(tmp_path):
    _write(tmp_path, "app.py", _lines(200))
    analyzer = _FakeAnalyzer(SimpleNamespace(start_line=40, end_line=60))
    frames = [Frame(filename="app.py", lineno=45), Frame(filename="app.py", lineno=50)]

    ctx = build_context_with_analyzer(tmp_path, frames, analyzer)

    assert ctx.count("### app.py") == 1
    assert "### app.py (lines 40-60)" in ctx


def test_context_with_analyzer_skips_denied_and_unsafe_paths(tmp_path):
    _write(tmp_path, ".env", "SECRET=hunter2\n")
    _write(tmp_path, "ok.py", "x = 1\n")
    analyzer = _FakeAnalyzer(SimpleNamespace(start_line=1, end_line=1))

    ctx = build_context_with_analyzer(
        tmp_path,
        [
            Frame(filename="ok.py", lineno=1),
            Frame(filename=".env", lineno=1),
            Frame(filename="../outside.py", lineno=1),
        ],
        analyzer,
    )

    assert "### ok.py" in ctx
    assert "hunter2" not in ctx
    assert ctx.count("###") == 1


def test_context_with_analyzer_respects_max_chars_like_window_builder(tmp_path):
    _write(tmp_path, "a.py", _lines(30))
    _write(tmp_path, "b.py", _lines(30))
    frames = [Frame(filename="a.py", lineno=5), Frame(filename="b.py", lineno=5)]
    analyzer = _FakeAnalyzer(None)

    full = build_context_with_analyzer(tmp_path, frames, analyzer)
    one = build_context_with_analyzer(tmp_path, frames, analyzer, max_chars=len(full) - 1)

    assert one == build_context(tmp_path, frames, max_chars=len(full) - 1)
    assert build_context_with_analyzer(tmp_path, frames, analyzer, max_chars=10) == ""


def test_analyzer_import_guard_allows_lightweight_imports():
    code = """
import sys

blocked = [
    "redis", "redis.asyncio", "editor", "editor.interfaces", "editor.service",
    "langchain", "langchain_core", "langchain_core.prompts",
    "langchain_core.output_parsers", "langchain_google_genai", "langchain_openai",
    "langchain_anthropic", "openai", "anthropic", "google",
]
for name in blocked:
    sys.modules[name] = None

from ai.core.error_context_collector import FunctionContext
from ai.workflows.config import LanguageConfig, SecurityConfig
from ai.workflows.enhanced_parsers import MultiLanguageFunctionAnalyzer

analyzer = MultiLanguageFunctionAnalyzer(
    SecurityConfig(enable_sandboxing=False), LanguageConfig()
)
assert FunctionContext and analyzer
assert "indexer.zoekt_client" not in sys.modules
print("ok")
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_real_analyzer_uses_function_range_from_non_main_thread(tmp_path):
    pytest.importorskip("tree_sitter")
    source = "module_value = 1\n\ndef target(value):\n    return value + 1\n\n" + _lines(200)
    _write(tmp_path, "app.py", source)

    def make_analyzer():
        from ai.workflows.config import LanguageConfig, SecurityConfig
        from ai.workflows.enhanced_parsers import MultiLanguageFunctionAnalyzer

        return MultiLanguageFunctionAnalyzer(
            SecurityConfig(enable_sandboxing=False), LanguageConfig()
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        analyzer = pool.submit(make_analyzer).result()
        ctx = pool.submit(
            build_context_with_analyzer,
            tmp_path,
            [Frame(filename="app.py", lineno=4)],
            analyzer,
        ).result()

    assert "### app.py (lines 3-4)" in ctx
    assert "return value + 1" in ctx
    assert "line1" not in ctx
