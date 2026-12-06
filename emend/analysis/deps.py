"""Static, bounded dependency context for a failing function."""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass
from pathlib import Path

from emend.analysis.functions import load_languages
from emend.analysis.imports import import_bindings, language_for, read_source
from emend.analysis.schemas import (Definition, enclosing_class, extract_definitions,
                                    parse_source, render_definition)
from emend.fixer.context import ContextPiece

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DependencyContext:
    text: str
    deps: int = 0
    deps_chars: int = 0
    class_chars: int = 0


def _python_function(tree: ast.AST, piece: ContextPiece):
    found = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        end = node.end_lineno or node.lineno
        if start == piece.start and end == piece.end and node.name == piece.name:
            found = node
    return found


def _python_uses(node: ast.AST) -> list[tuple[str, str | None]]:
    uses: list[tuple[int, int, str, str | None]] = []
    parents = {child: parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute):
            parent = parents.get(child)
            if isinstance(parent, ast.Attribute) and parent.value is child:
                continue
            base = child
            while isinstance(base, ast.Attribute):
                base = base.value
            if isinstance(base, ast.Name):
                uses.append((child.lineno, child.col_offset, base.id, child.attr))
        elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
            uses.append((child.lineno, child.col_offset, child.id, None))
    uses.sort(key=lambda item: (item[0], item[1], item[3] is None))
    return [(name, attr) for _, _, name, attr in uses]


def _js_function(tree, piece: ContextPiece):
    found = None
    stack = [tree]
    while stack:
        node = stack.pop()
        row, col = node.end_point
        end = max(node.start_point[0] + 1, row + (1 if col else 0))
        if node.start_point[0] + 1 == piece.start and end == piece.end:
            if node.type in {"function_declaration", "generator_function_declaration",
                             "method_definition", "lexical_declaration", "variable_declaration"}:
                found = node
        stack.extend(node.named_children)
    return found


def _js_uses(node, source: bytes) -> list[tuple[str, str | None]]:
    uses: list[tuple[int, str, str | None]] = []
    stack = [node]
    while stack:
        child = stack.pop()
        if child.type == "member_expression":
            obj = child.child_by_field_name("object")
            prop = child.child_by_field_name("property")
            if obj is not None and obj.type == "identifier" and prop is not None:
                uses.append((child.start_byte,
                             source[obj.start_byte:obj.end_byte].decode("utf-8"),
                             source[prop.start_byte:prop.end_byte].decode("utf-8")))
        elif child.type == "identifier":
            uses.append((child.start_byte, source[child.start_byte:child.end_byte].decode("utf-8"), None))
        stack.extend(child.named_children)
    uses.sort(key=lambda item: (item[0], item[2] is None))
    return [(name, attr) for _, name, attr in uses]


def build_dependency_context(
    worktree: Path, pieces: list[ContextPiece], layers: frozenset[str] | set[str],
    budget_chars: int,
) -> DependencyContext:
    """Render internal definitions used by function pieces, with a per-call parse cache."""
    if budget_chars <= 0 or not layers.intersection({"deps", "class"}):
        return DependencyContext("")
    cache: dict[str, tuple[str, str, object, list[Definition]] | None] = {}
    languages = load_languages()

    def load(rel: str):
        if rel not in cache:
            source = read_source(worktree, rel)
            language = language_for(rel)
            tree = parse_source(source, language, languages) if source is not None and language else None
            cache[rel] = (source, language, tree,
                          extract_definitions(source, language, tree)) if tree is not None else None
        return cache[rel]

    included: set[tuple[str, str, int]] = set()
    blocks: list[str] = []
    used_chars = 0
    dep_count = dep_chars = class_chars = 0

    def add(rel: str, definition: Definition, category: str) -> bool:
        nonlocal used_chars, dep_count, dep_chars, class_chars
        key = (rel, definition.name, definition.start_line)
        if key in included:
            return False
        if any(p.path == rel and p.start <= definition.start_line and
               p.end >= definition.end_line for p in pieces):
            return False
        block = render_definition(rel, definition)
        extra = len(block) + (1 if blocks else 0)
        if used_chars + extra > budget_chars:
            return False
        blocks.append(block)
        included.add(key)
        used_chars += extra
        if category == "class":
            class_chars += extra
        else:
            dep_count += 1
            dep_chars += extra
        return True

    for piece in pieces:
        if piece.kind != "function" or not piece.name:
            continue
        entry = load(piece.path)
        if entry is None:
            continue
        source, language, tree, same_file = entry
        function = _python_function(tree, piece) if language == "python" else _js_function(tree, piece)
        if function is None:
            continue
        if "class" in layers:
            enclosing = enclosing_class(source, language, piece.start, piece.end, tree)
            if enclosing is not None:
                add(piece.path, enclosing, "class")
        if "deps" not in layers or dep_count >= 8:
            continue
        def parsed_file(rel: str):
            value = load(rel)
            return value[2] if value is not None else None

        bindings = {item.local_name: item for item in import_bindings(worktree, piece.path,
                                                                      source, language, tree,
                                                                      parsed_file)}
        uses = (_python_uses(function) if language == "python" else
                _js_uses(function, source.encode("utf-8")))
        for name, attr in uses:
            if dep_count >= 8:
                break
            binding = bindings.get(name)
            if binding is not None:
                target = load(binding.target_rel_path)
                if target is None:
                    continue
                symbol = attr if binding.symbol is None else binding.symbol
                if symbol is None:
                    continue
                definition = next((d for d in target[3] if d.name == symbol), None)
                if definition is not None:
                    add(binding.target_rel_path, definition, "deps")
            else:
                definition = next((d for d in same_file if d.name == name), None)
                if definition is not None:
                    add(piece.path, definition, "deps")
    return DependencyContext("\n".join(blocks), dep_count, dep_chars, class_chars)
