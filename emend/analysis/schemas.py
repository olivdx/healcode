"""Bounded, line-numbered skeletons of source definitions."""

from __future__ import annotations

import ast
import io
import tokenize
from dataclasses import dataclass

from emend.analysis.functions import load_languages


@dataclass(frozen=True)
class Definition:
    name: str
    start_line: int
    end_line: int
    text: str
    kind: str


def _numbered(lines: list[str], numbers: list[int | None]) -> str:
    return "\n".join("      ..." if number is None else f"{number:>5}| {lines[number - 1]}"
                     for number in numbers)


def _start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno, *(part.lineno for part in decorators)])


def _header_end(node: ast.AST, lines: list[str]) -> int:
    body = getattr(node, "body", [])
    first = body[0].lineno if body else node.lineno
    # Multiline signatures finish immediately before the first body statement;
    # one-line definitions still include their declaration line.
    return max(node.lineno, min(first - 1, len(lines)))


def _doc_line(node: ast.AST) -> int | None:
    body = getattr(node, "body", [])
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        if isinstance(body[0].value.value, str):
            return body[0].lineno
    return None


def _trim_python_inline_header(line: str) -> str:
    depth = 0
    try:
        tokens = tokenize.generate_tokens(io.StringIO(line).readline)
        for token in tokens:
            if token.type != tokenize.OP:
                continue
            if token.string in "([{":
                depth += 1
            elif token.string in ")]}":
                depth -= 1
            elif token.string == ":" and depth == 0:
                return line[:token.end[1]]
    except tokenize.TokenError:
        pass
    return line


def _python_definition(node: ast.AST, lines: list[str], *, class_skeleton: bool = True) -> Definition:
    start = _start(node)
    end = node.end_lineno or node.lineno
    selected: list[int | None] = list(range(start, _header_end(node, lines) + 1))
    doc = _doc_line(node)
    if doc is not None and doc not in selected:
        selected.append(doc)
    if isinstance(node, ast.ClassDef) and class_skeleton:
        for child in node.body:
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                if child.lineno == (child.end_lineno or child.lineno):
                    selected.append(child.lineno)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                selected.extend(range(_start(child), _header_end(child, lines) + 1))
                selected.append(None)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        selected.append(None)
    selected = selected[:60]
    rendered_lines = list(lines)
    for child in getattr(node, "body", []):
        if child.lineno == node.lineno:
            rendered_lines[node.lineno - 1] = _trim_python_inline_header(lines[node.lineno - 1])
            break
    if isinstance(node, ast.ClassDef):
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if child.body and child.body[0].lineno == child.lineno:
                    rendered_lines[child.lineno - 1] = _trim_python_inline_header(
                        lines[child.lineno - 1])
    return Definition(node.name, start, end, _numbered(rendered_lines, selected),
                      "class" if isinstance(node, ast.ClassDef) else "function")


def _js_end(node) -> int:
    row, col = node.end_point
    return max(node.start_point[0] + 1, row + (1 if col else 0))


def _js_header_lines(node, source: str) -> list[int]:
    lines = source.splitlines()
    start = node.start_point[0] + 1
    stop = min(_js_end(node), len(lines))
    found: list[int] = []
    for number in range(start, stop + 1):
        found.append(number)
        if "{" in lines[number - 1] or ";" in lines[number - 1]:
            break
    return found


def _js_name(node, data: bytes) -> str | None:
    name = node.child_by_field_name("name")
    if name is not None:
        return data[name.start_byte:name.end_byte].decode("utf-8")
    if node.type in {"lexical_declaration", "variable_declaration"}:
        declarator = next((n for n in node.named_children if n.type == "variable_declarator"), None)
        if declarator is not None:
            name = declarator.child_by_field_name("name")
            if name is not None:
                return data[name.start_byte:name.end_byte].decode("utf-8")
    return None


def _js_definition(node, source: str, data: bytes) -> Definition | None:
    name = _js_name(node, data)
    if not name:
        return None
    lines = source.splitlines()
    start = node.start_point[0] + 1
    end = _js_end(node)
    numbers: list[int | None] = _js_header_lines(node, source)
    is_class = node.type == "class_declaration"
    if is_class:
        body = node.child_by_field_name("body")
        if body is not None:
            for child in body.named_children:
                if child.type in {"public_field_definition", "field_definition", "method_definition"}:
                    numbers.extend(_js_header_lines(child, source))
                    if child.type == "method_definition":
                        numbers.append(None)
    elif node.type in {"interface_declaration", "type_alias_declaration", "enum_declaration"}:
        numbers = list(range(start, min(end, start + 59, len(lines)) + 1))
    else:
        numbers.append(None)
    numbers = numbers[:60]
    if node.type in {"function_declaration", "generator_function_declaration",
                     "lexical_declaration", "variable_declaration", "class_declaration"} and numbers:
        for number in numbers:
            if number is None:
                continue
            line = lines[number - 1]
            if node.type in {"lexical_declaration", "variable_declaration"} and "=>" in line:
                before, after = line.split("=>", 1)
                lines[number - 1] = before + "=>" + (" {" if "{" in after else "")
            elif "{" in line:
                lines[number - 1] = line.split("{", 1)[0] + "{"
    return Definition(name, start, end, _numbered(lines, numbers),
                      "class" if is_class else "function")


def parse_source(source: str, language: str, languages: dict[str, object] | None = None):
    """Parse once for a per-job cache; return None for unsupported or malformed files."""
    if language == "python":
        try:
            return ast.parse(source)
        except SyntaxError:
            return None
    grammar = (languages if languages is not None else load_languages()).get(language)
    if grammar is None:
        return None
    from tree_sitter import Parser

    root = Parser(grammar).parse(source.encode("utf-8")).root_node
    return None if root.has_error else root


def extract_definitions(source: str, language: str, tree=None) -> list[Definition]:
    """Extract module-level named definitions; best effort for TS/JS."""
    tree = tree if tree is not None else parse_source(source, language)
    if tree is None:
        return []
    if language == "python":
        lines = source.splitlines()
        return [_python_definition(node, lines) for node in tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
    data = source.encode("utf-8")
    result: list[Definition] = []
    allowed = {"class_declaration", "function_declaration", "generator_function_declaration",
               "interface_declaration", "type_alias_declaration", "enum_declaration",
               "lexical_declaration", "variable_declaration"}
    for node in tree.named_children:
        candidates = node.named_children if node.type == "export_statement" else (node,)
        for candidate in candidates:
            if candidate.type not in allowed:
                continue
            if candidate.type in {"lexical_declaration", "variable_declaration"}:
                text = data[candidate.start_byte:candidate.end_byte].decode("utf-8")
                if "=>" not in text:
                    continue
            definition = _js_definition(candidate, source, data)
            if definition:
                result.append(definition)
    return result


def render_definition(rel: str, definition: Definition) -> str:
    return (f"### {rel} (definition: {definition.name}, lines "
            f"{definition.start_line}-{definition.end_line})\n{definition.text}")


def enclosing_class(source: str, language: str, start: int, end: int, tree=None) -> Definition | None:
    tree = tree if tree is not None else parse_source(source, language)
    if tree is None:
        return None
    if language == "python":
        lines = source.splitlines()
        found: ast.ClassDef | None = None
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.lineno <= start <= end <= (node.end_lineno or 0):
                if found is None or node.lineno >= found.lineno:
                    found = node
        return _python_definition(found, lines) if found is not None else None
    data = source.encode("utf-8")
    found = None
    stack = [tree]
    while stack:
        node = stack.pop()
        if node.type == "class_declaration" and node.start_point[0] + 1 <= start <= end <= _js_end(node):
            if found is None or node.start_byte > found.start_byte:
                found = node
        stack.extend(node.named_children)
    return _js_definition(found, source, data) if found is not None else None
