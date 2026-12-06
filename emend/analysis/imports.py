"""Resolve repository-local imports without importing repository modules."""

from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from emend.analysis.functions import load_languages
from emend.domain.paths import UnsafePathError, guarded_path

logger = logging.getLogger(__name__)
MAX_SOURCE_BYTES = 1024 * 1024
JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


@dataclass(frozen=True)
class ImportBinding:
    local_name: str
    target_rel_path: str
    symbol: str | None
    kind: str


def read_source(worktree: Path, rel: str) -> str | None:
    """Read only a small, permitted, regular UTF-8 file inside the worktree."""
    try:
        path = guarded_path(worktree, rel)
        if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
            return None
        with path.open("rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES + 1)
        return data.decode("utf-8") if len(data) <= MAX_SOURCE_BYTES else None
    except (UnsafePathError, OSError, UnicodeError, ValueError):
        logger.debug("dependency source unavailable")
        return None


def language_for(rel: str) -> str | None:
    suffix = PurePosixPath(rel).suffix.lower()
    if suffix in {".py", ".pyi"}:
        return "python"
    if suffix in {".js", ".jsx", ".mjs", ".cjs"}:
        return "javascript"
    if suffix in {".ts", ".mts", ".cts"}:
        return "typescript"
    if suffix == ".tsx":
        return "tsx"
    return None


def _module_file(worktree: Path, base: PurePosixPath) -> str | None:
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if read_source(worktree, candidate) is not None:
            return candidate
    return None


def _python_roots(worktree: Path, rel: str) -> list[PurePosixPath]:
    roots = [PurePosixPath("."), PurePosixPath("src")]
    parent = PurePosixPath(rel).parent
    while str(parent) not in {".", ""}:
        if read_source(worktree, str(parent / "__init__.py")) is None:
            roots.append(parent)
            break
        parent = parent.parent
    return list(dict.fromkeys(roots))


def _resolve_py(worktree: Path, rel: str, module: str, level: int = 0) -> str | None:
    pieces = tuple(part for part in module.split(".") if part)
    if level:
        base = PurePosixPath(rel).parent
        for _ in range(level - 1):
            base = base.parent
        roots = [base]
    else:
        roots = _python_roots(worktree, rel)
    for root in roots:
        path = root.joinpath(*pieces) if pieces else root
        found = _module_file(worktree, path)
        if found is not None:
            return found
    return None


def _reexport(worktree: Path, init_rel: str, symbol: str,
              parsed_file: Callable[[str], object | None] | None = None) -> tuple[str, str | None] | None:
    """Inspect one package initializer for a direct re-export; never recurse."""
    if parsed_file is None:
        source = read_source(worktree, init_rel)
        if source is None:
            return None
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None
    else:
        tree = parsed_file(init_rel)
        if not isinstance(tree, ast.Module):
            return None
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if (alias.asname or alias.name) != symbol:
                continue
            target = _resolve_py(worktree, init_rel, node.module or "", node.level)
            if target is not None and _module_defines(worktree, target, alias.name, parsed_file):
                return target, alias.name
    return None


def _module_defines(worktree: Path, rel: str, symbol: str,
                    parsed_file: Callable[[str], object | None] | None = None) -> bool:
    if parsed_file is None:
        source = read_source(worktree, rel)
        if source is None:
            return False
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return False
    else:
        tree = parsed_file(rel)
        if not isinstance(tree, ast.Module):
            return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == symbol:
                return True
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == symbol for target in targets):
                return True
    return False


def _python_imports(worktree: Path, rel: str, source: str, tree=None,
                    parsed_file: Callable[[str], object | None] | None = None) -> list[ImportBinding]:
    if tree is None:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []
    result: list[ImportBinding] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = _resolve_py(worktree, rel, alias.name)
                if target:
                    result.append(ImportBinding(alias.asname or alias.name.split(".")[0],
                                                target, None, "module"))
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_py(worktree, rel, node.module or "", node.level)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if base is None:
                    # Namespace packages need not have an __init__.py, but an
                    # imported submodule still has to resolve to a local file.
                    subname = ".".join(part for part in (node.module, alias.name) if part)
                    submodule = _resolve_py(worktree, rel, subname, node.level)
                    if submodule:
                        result.append(ImportBinding(alias.asname or alias.name,
                                                    submodule, None, "module"))
                    continue
                # A package submodule wins over an initializer attribute.
                submodule = None
                if base and base.endswith("/__init__.py"):
                    submodule = _module_file(worktree, PurePosixPath(base).parent / alias.name)
                if submodule:
                    result.append(ImportBinding(alias.asname or alias.name, submodule, None, "module"))
                elif base:
                    exported = (_reexport(worktree, base, alias.name, parsed_file)
                                if base.endswith("/__init__.py") else None)
                    if exported:
                        target, symbol = exported
                    elif _module_defines(worktree, base, alias.name, parsed_file):
                        target, symbol = base, alias.name
                    else:
                        continue
                    result.append(ImportBinding(alias.asname or alias.name, target, symbol, "symbol"))
    return result


def _js_file(worktree: Path, rel: str, specifier: str) -> str | None:
    if not specifier.startswith(("./", "../")):
        return None
    base = PurePosixPath(rel).parent / specifier
    # PurePosixPath preserves '..'; guarded_path resolves and rejects escapes.
    stem = str(base)
    candidates: list[str] = []
    suffix = base.suffix
    if suffix:
        if suffix == ".js":
            candidates.extend((stem[:-3] + ".ts", stem[:-3] + ".tsx"))
        candidates.append(stem)
    else:
        candidates.extend(stem + ext for ext in JS_EXTENSIONS)
        candidates.extend(stem + "/index" + ext for ext in JS_EXTENSIONS)
    for candidate in candidates:
        if read_source(worktree, candidate) is not None:
            return guarded_path(worktree, candidate).relative_to(worktree.resolve()).as_posix()
    return None


_SPEC = re.compile(r"(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*)['\"]([^'\"]+)['\"]")
_NAMED = re.compile(r"\b([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?")


def _js_imports(worktree: Path, rel: str, source: str, tree=None) -> list[ImportBinding]:
    data = source.encode("utf-8")
    if tree is None:
        kind = language_for(rel)
        language = load_languages().get(kind or "")
        if language is None:
            return []
        from tree_sitter import Parser

        root = Parser(language).parse(data).root_node
    else:
        root = tree
    if root.has_error:
        return []
    result: list[ImportBinding] = []
    for node in root.named_children:
        if node.type not in {"import_statement", "export_statement", "lexical_declaration", "variable_declaration"}:
            continue
        statement = data[node.start_byte:node.end_byte].decode("utf-8")
        found = _SPEC.search(statement)
        if found is None:
            continue
        target = _js_file(worktree, rel, found.group(1))
        if target is None:
            continue
        prefix = statement[:found.start()]
        if node.type == "export_statement" and " from " in statement:
            named = re.search(r"\{([^}]*)\}", prefix)
            if named:
                for item in named.group(1).split(","):
                    match = _NAMED.search(item.strip())
                    if match:
                        result.append(ImportBinding(match.group(2) or match.group(1), target,
                                                    match.group(1), "symbol"))
            continue
        if "require" in statement:
            match = re.search(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", statement)
            if match:
                result.append(ImportBinding(match.group(1), target, None, "module"))
            continue
        named = re.search(r"\{([^}]*)\}", prefix)
        if named:
            for item in named.group(1).split(","):
                match = _NAMED.search(item.strip())
                if match:
                    result.append(ImportBinding(match.group(2) or match.group(1), target,
                                                match.group(1), "symbol"))
        namespace = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", prefix)
        if namespace:
            result.append(ImportBinding(namespace.group(1), target, None, "module"))
        default = re.search(r"\bimport\s+(?:type\s+)?([A-Za-z_$][\w$]*)\s*(?:,|from)", prefix + "from")
        if default:
            result.append(ImportBinding(default.group(1), target, "default", "symbol"))
    return result


def import_bindings(worktree: Path, rel: str, source: str, language: str | None = None,
                    tree=None, parsed_file: Callable[[str], object | None] | None = None
                    ) -> list[ImportBinding]:
    """Return local bindings that resolve to repository files in one step."""
    language = language or language_for(rel)
    if language == "python":
        return _python_imports(worktree, rel, source, tree, parsed_file)
    if language in {"javascript", "typescript", "tsx"}:
        return _js_imports(worktree, rel, source, tree)
    return []
