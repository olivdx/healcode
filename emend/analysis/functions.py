"""Locate named functions in source text without executing repository code."""

import ast
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_JS_EXTS = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_TS_EXTS = frozenset({".ts", ".mts", ".cts"})
_CPP_EXTS = frozenset({".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"})
_FUNCTION_NODES = frozenset({
    "function_declaration", "generator_function_declaration",
    "function_expression", "generator_function", "arrow_function",
    "method_definition",
})
_DECLARATIONS = frozenset({"lexical_declaration", "variable_declaration"})


@dataclass(frozen=True)
class FunctionSpan:
    name: str
    start_line: int
    end_line: int
    language: str


def _line_count(source: str) -> int:
    return len(source.split("\n")) - (1 if source.endswith("\n") else 0)


def _python_span(source: str, target_line: int) -> FunctionSpan | None:
    tree = ast.parse(source)
    best: tuple[int, FunctionSpan] | None = None
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno or node.lineno
            if start <= target_line <= end and (best is None or depth > best[0]):
                best = depth, FunctionSpan(node.name, start, end, "python")
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return best[1] if best else None


def _node_text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8")


def _node_end(node) -> int:
    row, column = node.end_point
    return max(node.start_point[0] + 1, row + 1 if column > 0 else row)


def _name_from_target(node, source: bytes) -> str | None:
    if node is None:
        return None
    if node.type in {"identifier", "property_identifier", "private_property_identifier"}:
        return _node_text(node, source)
    if node.type in {"member_expression", "subscript_expression"}:
        return _name_from_target(node.child_by_field_name("property"), source)
    if node.type in {"string", "string_fragment"}:
        return _node_text(node, source).strip("'\"")
    return None


def _ts_name_and_span(node, source: bytes):
    """Return a name and optional declaration node containing only this function."""
    named = _name_from_target(node.child_by_field_name("name"), source)
    if named:
        return named, node
    parent = node.parent
    if parent is None:
        return None, node
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == node:
        name = _name_from_target(parent.child_by_field_name("name"), source)
        declaration = parent.parent
        if name and declaration is not None and declaration.type in _DECLARATIONS:
            declarators = [c for c in declaration.named_children if c.type == "variable_declarator"]
            span = declaration if len(declarators) == 1 else parent
            return name, span
        return name, parent
    if parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
        return _name_from_target(parent.child_by_field_name("left"), source), parent
    if parent.type == "pair" and parent.child_by_field_name("value") == node:
        return _name_from_target(parent.child_by_field_name("key"), source), parent
    if parent.type in {"field_definition", "public_field_definition"}:
        return _name_from_target(parent.child_by_field_name("name"), source), parent
    return None, node


def _ts_span(source: str, line: int, language, kind: str) -> FunctionSpan | None:
    from tree_sitter import Parser

    data = source.encode("utf-8")
    root = Parser(language).parse(data).root_node
    if root.has_error:
        return None
    best: tuple[int, FunctionSpan] | None = None
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if node.type in _FUNCTION_NODES:
            name, declaration = _ts_name_and_span(node, data)
            if name and name != "<anonymous>":
                start = declaration.start_point[0] + 1
                end = _node_end(declaration)
                if declaration.parent is not None:
                    outer = declaration.parent
                    if outer.type == "export_statement" and len([
                        child for child in outer.named_children if child.type != "comment"
                    ]) == 1:
                        start = outer.start_point[0] + 1
                        end = _node_end(outer)
                if start <= line <= end and (best is None or depth > best[0]):
                    best = depth, FunctionSpan(name, start, end, kind)
        stack.extend((child, depth + 1) for child in node.children if child.is_named)
    return best[1] if best else None


def _cpp_name(node, source: bytes) -> str | None:
    """Follow a C++ declarator to the function's unqualified name."""
    if node is None:
        return None
    if node.type in {"identifier", "field_identifier", "type_identifier",
                     "destructor_name", "operator_name"}:
        return _node_text(node, source)
    child = node.child_by_field_name("declarator") or node.child_by_field_name("name")
    if child is None and node.type == "qualified_identifier":
        named = node.named_children
        child = named[-1] if named else None
    return _cpp_name(child, source) if child is not None else None


def _cpp_span(source: str, line: int, language) -> FunctionSpan | None:
    from tree_sitter import Parser

    data = source.encode("utf-8")
    root = Parser(language).parse(data).root_node
    if root.has_error:
        return None
    best: tuple[int, FunctionSpan] | None = None
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if node.type == "function_definition":
            name = _cpp_name(node.child_by_field_name("declarator"), data)
            start = node.start_point[0] + 1
            end = _node_end(node)
            if name and start <= line <= end and (best is None or depth > best[0]):
                best = depth, FunctionSpan(name, start, end, "cpp")
        stack.extend((child, depth + 1) for child in node.children if child.is_named)
    return best[1] if best else None


class FunctionLocator:
    """Immutable grammar references; each analysis allocates its own parser."""

    def __init__(self, languages: dict[str, object] | None = None):
        if languages is None:
            languages = _load_languages()
        self._languages = dict(languages)

    @property
    def supported_languages(self) -> tuple[str, ...]:
        return ("python", *(name for name in ("javascript", "typescript", "tsx", "cpp") if name in self._languages))

    def analyze_function_at_line(
        self, file_content: str, file_path: str, target_line: int
    ) -> FunctionSpan | None:
        suffix = ""
        try:
            suffix = Path(file_path).suffix.lower()
            if not isinstance(file_content, str) or not isinstance(target_line, int):
                return None
            if target_line < 1 or target_line > _line_count(file_content):
                return None
            if suffix in {".py", ".pyi"}:
                return _python_span(file_content, target_line)
            if suffix in _CPP_EXTS and "cpp" in self._languages:
                return _cpp_span(file_content, target_line, self._languages["cpp"])
            kind = ("javascript" if suffix in _JS_EXTS else
                    "typescript" if suffix in _TS_EXTS else
                    "tsx" if suffix == ".tsx" else None)
            if kind and kind in self._languages:
                return _ts_span(file_content, target_line, self._languages[kind], kind)
        except Exception as exc:
            logger.debug("function locator %s: %s", suffix, type(exc).__name__)
        return None


def load_languages() -> dict[str, object]:
    loaders = (
        ("javascript", "tree_sitter_javascript", "language"),
        ("typescript", "tree_sitter_typescript", "language_typescript"),
        ("tsx", "tree_sitter_typescript", "language_tsx"),
        ("cpp", "tree_sitter_cpp", "language"),
    )
    result: dict[str, object] = {}
    for kind, module_name, attr in loaders:
        try:
            from importlib import import_module
            from tree_sitter import Language

            result[kind] = Language(getattr(import_module(module_name), attr)())
        except Exception as exc:
            logger.debug("function locator grammar %s: %s", kind, type(exc).__name__)
    return result


_load_languages = load_languages


def build_default_locator() -> FunctionLocator:
    return FunctionLocator()
