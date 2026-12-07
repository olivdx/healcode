from emend.fixer.syntax import check_syntax


def _f(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_python_valid_none(tmp_path):
    assert check_syntax(_f(tmp_path, "a.py", "x = 1\n")) is None


def test_python_invalid_reports_line(tmp_path):
    p = _f(tmp_path, "a.py", "x = 1\ndef f(:\n    pass\n")
    msg = check_syntax(p)
    assert msg is not None and msg.startswith(f"{p}:2:")


def test_js_invalid(tmp_path):
    p = _f(tmp_path, "a.js", "const a = 1;\nfunction f( {\n")
    msg = check_syntax(p)
    assert msg is not None and msg.startswith(f"{p}:")


def test_js_valid(tmp_path):
    assert check_syntax(_f(tmp_path, "a.mjs", "export const a = () => 1;\n")) is None
    assert check_syntax(_f(tmp_path, "b.jsx", "const a = <div>hi</div>;\n")) is None


def test_ts_valid(tmp_path):
    assert check_syntax(_f(tmp_path, "a.ts", "const a: number = 1;\ninterface X { y: string }\n")) is None


def test_ts_invalid(tmp_path):
    assert check_syntax(_f(tmp_path, "a.ts", "const a: = ;\n")) is not None


def test_tsx_valid(tmp_path):
    assert check_syntax(_f(tmp_path, "a.tsx", "const a = (p: {n: number}) => <div>{p.n}</div>;\n")) is None


def test_cpp_valid_sources_and_headers(tmp_path):
    for name in ("a.cpp", "a.cc", "a.cxx", "a.hpp", "a.hh", "a.hxx", "a.h"):
        assert check_syntax(_f(tmp_path, name, "int add(int a, int b) { return a + b; }\n")) is None


def test_cpp_invalid_reports_line(tmp_path):
    p = _f(tmp_path, "a.cpp", "int add() {\n  return ; +\n}\n")
    msg = check_syntax(p)
    assert msg is not None and msg.startswith(f"{p}:2:")


def test_unknown_extension_none(tmp_path):
    assert check_syntax(_f(tmp_path, "a.txt", "def f(:\n")) is None


def test_read_errors_return_message(tmp_path):
    assert check_syntax(tmp_path / "missing.py") is not None
    p = tmp_path / "bad.py"
    p.write_bytes(b"\xff\xfe\x00")
    assert check_syntax(p) is not None


def test_python_bom_valid(tmp_path):
    p = tmp_path / "a.py"
    p.write_bytes(b"\xef\xbb\xbfx = 1\n")
    assert check_syntax(p) is None


def test_python_coding_cookie_latin1(tmp_path):
    p = tmp_path / "a.py"
    p.write_bytes("# -*- coding: latin-1 -*-\nx = '\xe9'\n".encode("latin-1"))
    assert check_syntax(p) is None


def test_deep_nesting_does_not_raise(tmp_path):
    p = _f(tmp_path, "a.py", "x = " + "-" * 200000 + "1\n")
    assert check_syntax(p) is not None
