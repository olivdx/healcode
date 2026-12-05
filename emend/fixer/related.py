"""Small, deterministic call-site context for a primary function context."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from emend.domain.paths import UnsafePathError, guarded_path, normalize_frame_path
from emend.fixer.context import ContextPiece, _read_lines

if TYPE_CHECKING:
    from emend.gitops.workspace import GitWorkspace


_AMBIGUOUS_CALL_NAMES = frozenset({"main", "run", "get", "set", "test", "init"})
_CALL_WINDOW = 5


@dataclass(frozen=True)
class CallSite:
    rel: str
    line: int
    start_line: int
    end_line: int
    lines: tuple[str, ...]
    function_name: str | None = None

    @property
    def path(self) -> str:
        return self.rel

    @property
    def start(self) -> int:
        return self.start_line

    @property
    def end(self) -> int:
        return self.end_line


def _is_comment_or_definition(line: str, identifier: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "//", "*", "/*")):
        return True
    name = re.escape(identifier)
    return bool(
        re.match(rf"^(?:async\s+)?def\s+{name}\s*\(", stripped)
        or re.match(rf"^(?:pub(?:lic)?\s+)?fn\s+{name}\s*\(", stripped)
        or re.match(rf"^(?:async\s+)?func\s+{name}\s*\(", stripped)
        or re.match(rf"^function\s+{name}\s*\(", stripped)
        or re.match(rf"^class\s+{name}\s*\(", stripped)
    )


def _render_site(site: CallSite) -> str:
    body = "\n".join(
        f"{line:>5}| {text}"
        for line, text in zip(range(site.start_line, site.end_line + 1), site.lines)
    )
    return f"### related {site.rel} (lines {site.start_line}-{site.end_line})\n{body}\n"


def render_related(sites: list[CallSite], max_chars: int) -> str:
    """Render related call-site windows without exceeding the supplied budget."""
    out: list[str] = []
    total = 0
    for site in sites:
        block = _render_site(site)
        sep = 1 if out else 0
        if total + sep + len(block) > max_chars:
            break
        out.append(block)
        total += sep + len(block)
    return "\n".join(out)


def _target_range(piece: ContextPiece) -> tuple[str, int, int] | None:
    if piece.kind != "function" or not piece.function_name:
        return None
    if piece.function_name in _AMBIGUOUS_CALL_NAMES:
        return None
    return piece.path, piece.start_line, piece.end_line


def find_call_sites(
    workspace: "GitWorkspace",
    worktree: Path,
    pieces: list[ContextPiece],
    max_sites: int = 5,
    max_per_file: int = 2,
    max_chars: int = 15_000,
) -> list[CallSite]:
    """Find bounded exact-name call sites outside the failing function ranges.

    Search is restricted to tracked text through ``GitWorkspace.grep``.  Every
    selected result is read again through the normal guarded file reader before it
    becomes prompt context.
    """
    if max_sites <= 0 or max_per_file <= 0 or max_chars <= 0:
        return []
    targets = [_target_range(piece) for piece in pieces]
    targets = [target for target in targets if target is not None]
    if not targets:
        return []

    names = sorted(
        {
            piece.function_name
            for piece in pieces
            if _target_range(piece) is not None and piece.function_name is not None
        }
    )
    target_paths = {path for path, _, _ in targets}
    target_ranges = {(path, start, end) for path, start, end in targets}
    raw: list[tuple[str, int, str, str]] = []
    seen: set[tuple[str, int]] = set()
    grep_limit = max(50, max_sites * max_per_file * 20)
    for name in names:
        for raw_path, line, _ in workspace.grep(worktree, name, max_lines=grep_limit):
            rel = normalize_frame_path(raw_path)
            if not rel or (rel, line) in seen:
                continue
            try:
                target = guarded_path(worktree, rel)
            except UnsafePathError:
                continue
            if not target.is_file():
                continue
            loaded = _read_lines(worktree, rel)
            if loaded is None:
                continue
            canonical_rel, lines = loaded
            if not 1 <= line <= len(lines):
                continue
            text = lines[line - 1]
            if _is_comment_or_definition(text, name):
                continue
            if re.search(rf"\b{re.escape(name)}\s*\(", text) is None:
                continue
            if any(
                canonical_rel == path and start <= line <= end
                for path, start, end in target_ranges
            ):
                continue
            seen.add((rel, line))
            raw.append((canonical_rel, line, text, name))

    raw.sort(
        key=lambda item: (0 if item[0] not in target_paths else 1, item[0], item[1])
    )
    selected: list[tuple[str, int, str]] = []
    per_file: dict[str, int] = {}
    for rel, line, _, name in raw:
        if per_file.get(rel, 0) >= max_per_file:
            continue
        selected.append((rel, line, name))
        per_file[rel] = per_file.get(rel, 0) + 1
        if len(selected) >= max_sites:
            break

    by_file: dict[str, list[tuple[int, str]]] = {}
    for rel, line, name in selected:
        by_file.setdefault(rel, []).append((line, name))

    sites: list[CallSite] = []
    for rel in sorted(by_file, key=lambda path: (0 if path not in target_paths else 1, path)):
        loaded = _read_lines(worktree, rel)
        if loaded is None:
            continue
        _, lines = loaded
        file_sites: list[CallSite] = []
        for line, name in by_file[rel]:
            start = max(1, line - _CALL_WINDOW)
            end = min(len(lines), line + _CALL_WINDOW)
            if file_sites and start <= file_sites[-1].end_line + 1:
                previous = file_sites[-1]
                end = max(previous.end_line, end)
                file_sites[-1] = CallSite(
                    rel,
                    previous.line,
                    previous.start_line,
                    end,
                    tuple(lines[previous.start_line - 1:end]),
                    previous.function_name,
                )
            else:
                file_sites.append(
                    CallSite(rel, line, start, end, tuple(lines[start - 1:end]), name)
                )
        sites.extend(file_sites)

    result: list[CallSite] = []
    current_text = ""
    for site in sites:
        candidate = render_related(result + [site], max_chars)
        if len(candidate) == len(current_text):
            break
        result.append(site)
        current_text = candidate
    return result
