import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from emend.domain.error_event import Frame
from emend.domain.paths import UnsafePathError, guarded_path, normalize_frame_path

logger = logging.getLogger(__name__)

_WINDOW = 40
_NO_LINE_HEAD = 80
_MAX_FILE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ContextPiece:
    """One primary-context range, including how that range was selected."""

    path: str
    start_line: int
    end_line: int
    kind: str
    function_name: str | None = None

    @property
    def rel(self) -> str:
        return self.path

    @property
    def start(self) -> int:
        return self.start_line

    @property
    def end(self) -> int:
        return self.end_line

    @property
    def name(self) -> str | None:
        return self.function_name


@dataclass
class ContextBuildResult:
    text: str
    pieces: list[ContextPiece]


def _read_lines(worktree: Path, filename: str) -> tuple[str, list[str]] | None:
    rel = normalize_frame_path(filename)
    try:
        target = guarded_path(worktree, rel)
    except UnsafePathError:
        logger.debug("context: skipping unsafe or denied frame path")
        return None
    try:
        if not target.is_file() or target.stat().st_size > _MAX_FILE_BYTES:
            return None
        text = target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        logger.debug("context: skipping unreadable frame file")
        return None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in lines]
    if not lines:
        return None
    return target.relative_to(worktree.resolve()).as_posix(), lines


def _merge(windows: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _render_context(
    per_file: dict[str, tuple[list[str], list[tuple[int, int]]]], max_chars: int
) -> str:
    out: list[str] = []
    total = 0
    for rel, (lines, windows) in per_file.items():
        for a, b in _merge(windows):
            body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(a, b + 1))
            block = f"### {rel} (lines {a}-{b})\n{body}\n"
            sep = 1 if out else 0
            if total + sep + len(block) > max_chars:
                return "\n".join(out)
            out.append(block)
            total += sep + len(block)
    return "\n".join(out)


def build_context_ex(
    worktree: Path,
    frames: list[Frame],
    analyzer: Any | None = None,
    max_chars: int = 60_000,
) -> ContextBuildResult:
    """Build primary context and record the range selected for each loaded frame."""
    # Frames are ordered outermost -> innermost; deepest first.
    per_file: dict[str, tuple[list[str], list[tuple[int, int]]]] = {}
    pieces: list[ContextPiece] = []
    for frame in reversed(frames):
        if not frame.in_app:
            continue
        loaded = _read_lines(worktree, frame.filename)
        if loaded is None:
            continue
        rel, lines = loaded
        if rel not in per_file:
            per_file[rel] = (lines, [])
        windows = per_file[rel][1]
        n = len(lines)
        function_name: str | None = None
        if frame.lineno is None:
            start, end = 1, min(n, _NO_LINE_HEAD)
            kind = "window"
        else:
            ln = min(max(frame.lineno, 1), n)
            function_range: tuple[int, int] | None = None
            if analyzer is not None:
                try:
                    result = analyzer.analyze_function_at_line("\n".join(lines), rel, ln)
                    candidate_start = getattr(result, "start_line", None)
                    candidate_end = getattr(result, "end_line", None)
                    if (
                        isinstance(candidate_start, int)
                        and isinstance(candidate_end, int)
                        and 1 <= candidate_start <= ln <= candidate_end <= n
                        and candidate_end - candidate_start + 1 <= 150
                    ):
                        function_range = (candidate_start, candidate_end)
                        candidate_name = getattr(result, "name", None)
                        if isinstance(candidate_name, str) and candidate_name:
                            function_name = candidate_name
                except Exception:
                    logger.debug(
                        "context: function analyzer failed; using line window", exc_info=True
                    )
            if function_range is None:
                start, end = max(1, ln - _WINDOW), min(n, ln + _WINDOW)
                kind = "window"
            else:
                start, end = function_range
                kind = "function"
        windows.append((start, end))
        pieces.append(ContextPiece(rel, start, end, kind, function_name))
    return ContextBuildResult(_render_context(per_file, max_chars), pieces)


def build_context(worktree: Path, frames: list[Frame], max_chars: int = 60_000) -> str:
    return build_context_ex(worktree, frames, None, max_chars).text


def build_context_with_analyzer(
    worktree: Path,
    frames: list[Frame],
    analyzer: Any,
    max_chars: int = 60_000,
) -> str:
    return build_context_ex(worktree, frames, analyzer, max_chars).text
