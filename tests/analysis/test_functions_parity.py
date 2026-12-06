"""Characterize deliberate differences from the legacy function analyzer."""

import pytest

from emend.analysis.functions import build_default_locator


PYTHON_CASES = {
    "py_first": ("def f():\n    return 1", "a.py", 1),
    "py_middle": ("def f():\n    x = 1\n    return x", "a.py", 2),
    "py_last": ("def f():\n    return 1", "a.py", 2),
    "py_async": ("async def load():\n    return 1", "a.py", 2),
    "py_method": ("class C:\n    def handle(self):\n        return 1", "a.py", 3),
    "py_signature": ("def many(\n    a,\n    b,\n):\n    return a + b", "a.py", 2),
    "py_nested": ("def outer():\n    def inner():\n        return 1\n    return inner()", "a.py", 3),
    "py_decorator": ("@decorate\ndef f():\n    return 1", "a.py", 1),
    "py_decorator_body": ("@decorate\ndef f():\n    return 1", "a.py", 3),
    "py_module": ("x = 1\ndef f(): pass", "a.py", 1),
    "py_lambda": ("def f():\n    g = lambda x: x\n    return g(1)", "a.py", 2),
}

JS_TS_CASES = {
    "js_first": ("function f() {\n return 1;\n}", "a.js", 1),
    "js_middle": ("function f() {\n const x = 1;\n return x;\n}", "a.js", 2),
    "js_last": ("function f() {\n return 1;\n}", "a.js", 3),
    "js_arrow": ("const f = () => {\n return 1;\n};", "a.js", 2),
    "js_method": ("class C {\n f() { return 1; }\n}", "a.js", 2),
    "js_export": ("export default function f() {\n return 1;\n}", "a.js", 2),
    "ts_decl": ("function f(): number {\n return 1;\n}", "a.ts", 2),
    "ts_arrow": ("const f = (): number => {\n return 1;\n};", "a.ts", 2),
    "ts_generator": ("function* gen<T>(): Generator<T> {\n yield 1 as T;\n}", "a.ts", 2),
    "js_const_export": ("export const f =\n  () => { return 1; };", "a.js", 2),
}

EXPECTED_DIFFS = {
    "py_nested": "Legacy ast.walk returns the enclosing function; native chooses innermost.",
    "py_decorator": "Legacy AST excludes decorators and misses their lines.",
    "py_decorator_body": "Legacy AST starts at def, native includes decorator.",
    "ts_generator": "Legacy tree-sitter node list omits generator_function_declaration.",
    "js_const_export": "Legacy expression spans omit const/export lines or fall back to regex.",
}


@pytest.mark.parametrize("key", [*PYTHON_CASES, *JS_TS_CASES])
def test_legacy_parity(key):
    pytest.importorskip("ai.workflows.enhanced_parsers")
    from ai.workflows.config import LanguageConfig, SecurityConfig
    from ai.workflows.enhanced_parsers import MultiLanguageFunctionAnalyzer

    source, path, line = (PYTHON_CASES | JS_TS_CASES)[key]
    legacy = MultiLanguageFunctionAnalyzer(
        SecurityConfig(enable_sandboxing=False), LanguageConfig()
    ).analyze_function_at_line(source, path, line)
    native = build_default_locator().analyze_function_at_line(source, path, line)
    old = (legacy.name, legacy.start_line, legacy.end_line) if legacy else None
    new = (native.name, native.start_line, native.end_line) if native else None
    if key in EXPECTED_DIFFS:
        assert old != new, f"{key}: expected difference no longer applies"
    else:
        assert old == new, f"{key}: unlisted parity difference: {old} != {new}"
