import ast
from pathlib import Path

import tree_sitter_cpp
import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

_JS_EXTS = {".js", ".jsx", ".mjs", ".cjs"}
_CPP_EXTS = {".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"}
_SUPPORTED_EXTS = {".py", ".ts", ".tsx"} | _JS_EXTS | _CPP_EXTS


def _first_error_line(node: Node) -> int:
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type == "ERROR" or n.is_missing:
            return n.start_point[0] + 1
        if n.has_error:
            stack.extend(reversed(n.children))
    return node.start_point[0] + 1


def _ts_check(lang_ptr, source: bytes, path: Path) -> str | None:
    parser = Parser(Language(lang_ptr))
    root = parser.parse(source).root_node
    if not root.has_error:
        return None
    return f"{path}:{_first_error_line(root)}: syntax error"


def check_syntax(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix not in _SUPPORTED_EXTS:
        return None
    try:
        source = path.read_bytes()
    except OSError as exc:
        return f"{path}:1: cannot read file ({exc.__class__.__name__})"
    try:
        if suffix == ".py":
            try:
                ast.parse(source, filename=str(path))
            except SyntaxError as exc:
                return f"{path}:{exc.lineno or 1}: {exc.msg}"
            except ValueError as exc:  # e.g. null bytes
                return f"{path}:1: {exc}"
            return None
        try:
            source.decode("utf-8")
        except UnicodeDecodeError:
            return f"{path}:1: file is not valid UTF-8"
        if suffix in _JS_EXTS:
            return _ts_check(tree_sitter_javascript.language(), source, path)
        if suffix == ".ts":
            return _ts_check(tree_sitter_typescript.language_typescript(), source, path)
        if suffix == ".tsx":
            return _ts_check(tree_sitter_typescript.language_tsx(), source, path)
        return _ts_check(tree_sitter_cpp.language(), source, path)
    except (MemoryError, RecursionError):
        return f"{path}:1: file too complex to parse"
