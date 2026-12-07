from pathlib import Path

import pytest

from emend.analysis.deps import build_dependency_context
from emend.analysis.functions import FunctionLocator, load_languages, _load_languages
from emend.analysis.imports import import_bindings, read_source
from emend.analysis.schemas import extract_definitions, render_definition
from emend.fixer.context import ContextPiece


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _piece(root: Path, rel: str, line: int) -> ContextPiece:
    source = read_source(root, rel)
    span = FunctionLocator().analyze_function_at_line(source, rel, line)
    assert span is not None
    return ContextPiece(rel, span.start_line, span.end_line, "function", span.name)


def test_python_imports_absolute_relative_alias_src_submodule_and_reexport(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "from .impl import exported\n")
    _write(tmp_path, "pkg/impl.py", "def exported(): pass\n")
    _write(tmp_path, "pkg/sub.py", "def other(): pass\n")
    _write(tmp_path, "src/tools.py", "def tool(): pass\n")
    _write(tmp_path, "pkg/inner/__init__.py", "")
    _write(tmp_path, "pkg/inner/mod.py", "from ..impl import exported as e\n")
    source = ("from pkg import sub, exported as x\nfrom tools import tool as t\n"
              "import pkg.impl as module\nimport json\nfrom absent import nope\n"
              "from pkg import missing\nfrom pkg.impl import missing_too\n")
    bindings = import_bindings(tmp_path, "app.py", source)
    mapped = {b.local_name: (b.target_rel_path, b.symbol) for b in bindings}
    assert mapped == {
        "sub": ("pkg/sub.py", None),
        "x": ("pkg/impl.py", "exported"),
        "t": ("src/tools.py", "tool"),
        "module": ("pkg/impl.py", None),
    }
    relative = import_bindings(tmp_path, "pkg/inner/mod.py", "from ..impl import exported as e\n")
    assert [(b.local_name, b.target_rel_path, b.symbol) for b in relative] == [
        ("e", "pkg/impl.py", "exported")]


def test_python_schemas_preserve_line_numbers_and_omit_bodies():
    source = ("@decorator\nclass Box:\n    \"\"\"First line.\n    More.\"\"\"\n"
              "    field: int = 1\n    @staticmethod\n    async def run(\n        arg: int,\n    ) -> int:\n"
              "        return arg\n    class Nested:\n        pass\n")
    definition = extract_definitions(source, "python")[0]
    rendered = render_definition("box.py", definition)
    assert "### box.py (definition: Box, lines 1-12)" in rendered
    assert "    1| @decorator" in rendered
    assert "    5|     field: int = 1" in rendered
    assert "    7|     async def run(" in rendered
    assert "   11|     class Nested:" in rendered
    assert "return arg" not in rendered
    assert "      ..." in rendered


def test_namespace_package_submodule_resolves_without_initializer(tmp_path):
    _write(tmp_path, "namespace/sub.py", "def helper(): return 1\n")
    source = "from namespace import sub as mod\n"
    assert [(b.local_name, b.target_rel_path, b.symbol) for b in
            import_bindings(tmp_path, "app.py", source)] == [("mod", "namespace/sub.py", None)]
    assert [(b.local_name, b.target_rel_path) for b in
            import_bindings(tmp_path, "namespace/app.py", "from . import sub\n")] == [
                ("sub", "namespace/sub.py")]


def test_inline_function_bodies_are_not_rendered():
    source = "def short(x: int) -> int: return x + 1\n"
    rendered = render_definition("short.py", extract_definitions(source, "python")[0])
    assert "def short(x: int) -> int:" in rendered
    assert "return x + 1" not in rendered
    cls = "class Box:\n    def run(self): return 42\n    class Inner: pass\n"
    rendered_class = render_definition("box.py", extract_definitions(cls, "python")[0])
    assert "def run(self):" in rendered_class
    assert "class Inner:" in rendered_class
    assert "return 42" not in rendered_class and "pass" not in rendered_class


def test_python_deps_used_names_same_file_class_and_budget(tmp_path):
    _write(tmp_path, "helper.py", "def add(x: int) -> int:\n    return x + 1\n")
    _write(tmp_path, "app.py", "from helper import add\n\ndef local(x):\n    return x * 2\n\n"
           "class Box:\n    value: int = 1\n    def run(self, x):\n        return add(local(x))\n")
    piece = _piece(tmp_path, "app.py", 9)
    result = build_dependency_context(tmp_path, [piece], frozenset({"deps", "class"}), 10_000)
    assert result.deps == 2
    assert result.class_chars > 0
    assert "definition: Box" in result.text
    assert "definition: add" in result.text
    assert "definition: local" in result.text
    assert result.text.index("definition: add") < result.text.index("definition: local")
    assert "return x + 1" not in result.text
    assert build_dependency_context(tmp_path, [piece], {"deps", "class"}, 10).text == ""
    assert build_dependency_context(tmp_path, [ContextPiece("app.py", 8, 9, "window", "run")],
                                    {"deps", "class"}, 10_000).text == ""
    only_deps = build_dependency_context(tmp_path, [piece], {"deps"}, 10_000)
    first = only_deps.text.split("\n### ", 1)[0]
    bounded = build_dependency_context(tmp_path, [piece], {"deps"}, len(first))
    assert bounded.deps == 1 and bounded.text == first
    assert build_dependency_context(tmp_path, [piece], {"deps"}, len(first)) == bounded


def test_dependency_source_safety_and_bad_syntax(tmp_path):
    _write(tmp_path, "app.py", "from secret import leak\nfrom bad import broken\n"
           "def fail():\n    return leak() + broken()\n")
    _write(tmp_path, "secret.py", "def leak(): return 1\n")
    _write(tmp_path, "bad.py", "def broken(:\n")
    (tmp_path / "secret.py").unlink()
    try:
        (tmp_path / "secret.py").symlink_to("/etc/passwd")
    except OSError:
        pytest.skip("symlinks unavailable")
    piece = _piece(tmp_path, "app.py", 4)
    result = build_dependency_context(tmp_path, [piece], {"deps"}, 10_000)
    assert result.text == ""
    _write(tmp_path, ".env", "KEY=secret\n")
    assert read_source(tmp_path, ".env") is None
    _write(tmp_path, "large.py", "x" * (1024 * 1024 + 1))
    assert read_source(tmp_path, "large.py") is None
    (tmp_path / "bytes.py").write_bytes(b"\xff")
    assert read_source(tmp_path, "bytes.py") is None


def test_js_imports_and_schemas(tmp_path):
    pytest.importorskip("tree_sitter")
    assert load_languages().keys() == _load_languages().keys()
    _write(tmp_path, "dep.ts", "export function helper(x: number): number { return x + 1; }\n")
    _write(tmp_path, "types.ts", "export interface Shape { size: number }\n")
    _write(tmp_path, "index.ts", "export const indexFn = (x: number) => x;\n")
    source = ("import { helper as h } from './dep.js';\n"
              "import type { Shape } from './types';\n"
              "import * as idx from './index';\n"
              "import { x } from 'external';\n"
              "export function fail(): number { return h(1); }\n")
    _write(tmp_path, "app.ts", source)
    mapped = {b.local_name: (b.target_rel_path, b.symbol)
              for b in import_bindings(tmp_path, "app.ts", source)}
    assert mapped == {"h": ("dep.ts", "helper"), "Shape": ("types.ts", "Shape"),
                      "idx": ("index.ts", None)}
    piece = _piece(tmp_path, "app.ts", 5)
    result = build_dependency_context(tmp_path, [piece], {"deps"}, 10_000)
    assert "definition: helper" in result.text
    assert "return x + 1" not in result.text
    definitions = extract_definitions("interface Thing { x: number }\n"
                                      "type Maybe = string | null;\n"
                                      "enum Kind { One, Two }\n", "typescript")
    assert {d.name for d in definitions} == {"Thing", "Maybe", "Kind"}


def test_js_require_extensions_index_and_class_skeleton(tmp_path):
    pytest.importorskip("tree_sitter")
    for rel in ("alpha.tsx", "beta.jsx", "gamma.mjs", "delta.cjs", "epsilon.mts",
                "zeta.cts", "folder/index.ts"):
        _write(tmp_path, rel, "export function value() { return 1; }\n")
    source = ("const alpha = require('./alpha');\n"
              "import { value as beta } from './beta';\n"
              "import { value as gamma } from './gamma';\n"
              "import { value as delta } from './delta';\n"
              "import { value as epsilon } from './epsilon';\n"
              "import { value as zeta } from './zeta';\n"
              "import { value as folder } from './folder';\n")
    mapped = {b.local_name: b.target_rel_path
              for b in import_bindings(tmp_path, "app.ts", source)}
    assert mapped == {"alpha": "alpha.tsx", "beta": "beta.jsx", "gamma": "gamma.mjs",
                      "delta": "delta.cjs", "epsilon": "epsilon.mts", "zeta": "zeta.cts",
                      "folder": "folder/index.ts"}
    ts = ("export class Box {\n  value: number = 1;\n"
          "  constructor(x: number) { this.value = x; }\n"
          "  run(): number { return this.value; }\n}\n"
          "export const arrow = (x: number) => x + 1;\n")
    definitions = {d.name: d for d in extract_definitions(ts, "typescript")}
    rendered = render_definition("box.ts", definitions["Box"])
    assert "value: number" in rendered and "constructor(x: number)" in rendered
    assert "run(): number" in rendered
    assert "this.value = x" not in rendered and "return this.value" not in rendered
    assert "x + 1" not in render_definition("box.ts", definitions["arrow"])
