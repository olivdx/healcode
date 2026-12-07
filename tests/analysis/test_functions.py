from concurrent.futures import ThreadPoolExecutor

import pytest

from emend.analysis.functions import FunctionSpan, build_default_locator
from emend.domain.error_event import Frame
from emend.fixer.context import build_context_ex, build_context_with_analyzer


@pytest.fixture(scope="module")
def locator():
    return build_default_locator()


@pytest.mark.parametrize("source,line,name,start,end", [
    ("def f():\n    pass", 1, "f", 1, 2),
    ("class C:\n    def handle(self):\n        pass", 3, "handle", 2, 3),
    ("async def load():\n    return 1", 2, "load", 1, 2),
    ("@wrap\n@other\ndef f():\n    pass", 1, "f", 1, 4),
    ("def outer():\n    def inner():\n        return 1\n    return inner()", 3, "inner", 2, 3),
    ("def f():\n    x = lambda a: a + 1\n    return x(1)", 2, "f", 1, 3),
    ("def f(\n    x: int,\n    y: int,\n):\n    return x + y", 3, "f", 1, 5),
    ("x = 1\ndef f(): pass", 1, None, None, None),
    ("class C:\n    x = 1\n    def f(self): pass", 2, None, None, None),
    ("def broken(:\n    pass", 1, None, None, None),
])
def test_python(locator, source, line, name, start, end):
    result = locator.analyze_function_at_line(source, "file.PY", line)
    assert result == (FunctionSpan(name, start, end, "python") if name else None)


@pytest.mark.parametrize("path,source,line,name,start,end,language", [
    ("a.js", "function work() {\n return 1;\n}", 2, "work", 1, 3, "javascript"),
    ("a.jsx", "class C {\n handle() { return 1; }\n}", 2, "handle", 2, 2, "javascript"),
    ("a.mjs", "const f = () => {\n return 1;\n};", 2, "f", 1, 3, "javascript"),
    ("a.cjs", "export default function work() {\n return 1;\n}", 2, "work", 1, 3, "javascript"),
    ("a.ts", "const f = async () => {\n await go();\n};", 2, "f", 1, 3, "typescript"),
    ("a.mts", "function outer() {\n xs.map(x => x + 1);\n}", 2, "outer", 1, 3, "typescript"),
    ("a.tsx", "export const App = () => {\n return <div/>;\n};", 2, "App", 1, 3, "tsx"),
    ("a.js", "function* gen() {\n yield 1;\n}", 2, "gen", 1, 3, "javascript"),
    ("a.js", "const obj = {\n go() { return 1; }\n};", 2, "go", 2, 2, "javascript"),
    ("a.js", "xs.map(x => x + 1);", 1, None, None, None, None),
    ("a.cts", "class C {\n f = () => 1;\n}", 2, "f", 2, 2, "typescript"),
    ("a.js", "obj.f = () => 1;", 1, "f", 1, 1, "javascript"),
])
def test_javascript_typescript(locator, path, source, line, name, start, end, language):
    result = locator.analyze_function_at_line(source, path, line)
    assert result == (FunctionSpan(name, start, end, language) if name else None)


@pytest.mark.parametrize("source,end", [
    ("function f() {\n  return 1;\n}", 3),
    ("function f() {\n  return 1;\n}\n\n", 3),
])
def test_exclusive_end_point(locator, source, end):
    assert locator.analyze_function_at_line(source, "a.js", end) == FunctionSpan(
        "f", 1, end, "javascript"
    )


@pytest.mark.parametrize("path", ["a.rs", "a.java", "a.go", "a"])
def test_unsupported(locator, path):
    assert locator.analyze_function_at_line("function f() {}", path, 1) is None


def test_bad_inputs_return_none(locator):
    for line in (0, 3):
        assert locator.analyze_function_at_line("def f(): pass", "a.py", line) is None
    assert locator.analyze_function_at_line("def f(): pass", "a.py", 1).name == "f"
    assert locator.analyze_function_at_line("\ud800", "a.js", 1) is None
    assert locator.analyze_function_at_line("function f( {", "a.js", 1) is None
    deep = "(" * 1000 + "1" + ")" * 1000
    assert locator.analyze_function_at_line(deep, "a.py", 1) is None


def test_missing_tree_sitter_grammars_leave_python_available(monkeypatch):
    import emend.analysis.functions as functions

    monkeypatch.setattr(functions, "_load_languages", lambda: {})
    locator = functions.build_default_locator()
    assert locator.supported_languages == ("python",)
    assert locator.analyze_function_at_line("def f(): pass", "a.py", 1).name == "f"
    assert locator.analyze_function_at_line("function f() {}", "a.js", 1) is None


@pytest.mark.parametrize("path,source,line,name,start,end", [
    ("src/math.cpp", "int add(int a, int b) {\n  return a + b;\n}\n", 2, "add", 1, 3),
    ("src/worker.cc", "int Worker::run(int x) { return x + 1; }\n", 1, "run", 1, 1),
    ("include/worker.hpp", "class Worker {\npublic:\n  int run() { return 1; }\n};\n", 3, "run", 3, 3),
])
def test_cpp_named_function_context(locator, path, source, line, name, start, end):
    assert locator.analyze_function_at_line(source, path, line) == FunctionSpan(
        name, start, end, "cpp"
    )


def test_cpp_invalid_source_falls_back_to_window(locator, tmp_path):
    source = "int add() {\n  return ; +\n}\n"
    (tmp_path / "bad.cpp").write_text(source, encoding="utf-8")
    result = build_context_ex(tmp_path, [Frame(filename="bad.cpp", lineno=2)], locator)
    assert result.pieces[0].kind == "window"
    assert result.text.startswith("### bad.cpp (lines 1-3)")


def test_shared_locator_concurrent(locator):
    samples = [
        ("def f():\n    return 1", "a.py", 2),
        ("const f = () => {\n return 1;\n};", "a.js", 2),
        ("export const App = () => <div/>;", "a.tsx", 1),
    ]
    expected = [locator.analyze_function_at_line(*sample) for sample in samples]
    with ThreadPoolExecutor(max_workers=8) as pool:
        got = list(pool.map(lambda i: locator.analyze_function_at_line(*samples[i % 3]), range(240)))
    assert got == [expected[i % 3] for i in range(240)]


def test_context_contract_in_thread(locator, tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n\ndef f():\n    return 1\n" + "\nx = 1" * 100)
    frames = [Frame(filename="a.py", lineno=4)]
    with ThreadPoolExecutor(max_workers=1) as pool:
        text = pool.submit(build_context_with_analyzer, tmp_path, frames, locator).result()
        result = pool.submit(build_context_ex, tmp_path, frames, locator).result()
    assert text.startswith("### a.py (lines 3-4)")
    assert result.text == text
    assert result.pieces[0].kind == "function"
    assert result.pieces[0].function_name == "f"
