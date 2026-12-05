import logging
from pathlib import Path
from typing import Any

from emend.domain.error_event import Frame
from emend.domain.paths import UnsafePathError, guarded_path, normalize_frame_path

logger = logging.getLogger(__name__)

_WINDOW = 40
_NO_LINE_HEAD = 80
_MAX_FILE_BYTES = 1024 * 1024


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


def build_context(worktree: Path, frames: list[Frame], max_chars: int = 60_000) -> str:
    # Frames are ordered outermost -> innermost; deepest first.
    per_file: dict[str, tuple[list[str], list[tuple[int, int]]]] = {}
    for frame in reversed(frames):
        if not frame.in_app:
            continue
        loaded = _read_lines(worktree, frame.filename)
        if loaded is None:
            continue
        key = loaded[0]
        if key not in per_file:
            per_file[key] = (loaded, [])  # type: ignore[assignment]
        (rel, lines), windows = per_file[key]  # type: ignore[misc]
        n = len(lines)
        if frame.lineno is None:
            windows.append((1, min(n, _NO_LINE_HEAD)))
        else:
            ln = min(max(frame.lineno, 1), n)
            windows.append((max(1, ln - _WINDOW), min(n, ln + _WINDOW)))

    out: list[str] = []
    total = 0
    for (rel, lines), windows in per_file.values():  # type: ignore[misc]
        for a, b in _merge(windows):
            body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(a, b + 1))
            block = f"### {rel} (lines {a}-{b})\n{body}\n"
            sep = 1 if out else 0
            if total + sep + len(block) > max_chars:
                return "\n".join(out)
            out.append(block)
            total += sep + len(block)
    return "\n".join(out)


def build_context_with_analyzer(
    worktree: Path,
    frames: list[Frame],
    analyzer: Any,
    max_chars: int = 60_000,
) -> str:
    # Frames are ordered outermost -> innermost; deepest first.
    per_file: dict[str, tuple[list[str], list[tuple[int, int]]]] = {}
    for frame in reversed(frames):
        if not frame.in_app:
            continue
        loaded = _read_lines(worktree, frame.filename)
        if loaded is None:
            continue
        key = loaded[0]
        if key not in per_file:
            per_file[key] = (loaded, [])  # type: ignore[assignment]
        (rel, lines), windows = per_file[key]  # type: ignore[misc]
        n = len(lines)
        if frame.lineno is None:
            windows.append((1, min(n, _NO_LINE_HEAD)))
            continue

        ln = min(max(frame.lineno, 1), n)
        function_range: tuple[int, int] | None = None
        try:
            result = analyzer.analyze_function_at_line("\n".join(lines), rel, ln)
            start = getattr(result, "start_line", None)
            end = getattr(result, "end_line", None)
            if (
                isinstance(start, int)
                and isinstance(end, int)
                and 1 <= start <= ln <= end <= n
                and end - start + 1 <= 150
            ):
                function_range = (start, end)
        except Exception:
            logger.debug("context: function analyzer failed; using line window", exc_info=True)

        if function_range is not None:
            windows.append(function_range)
        else:
            windows.append((max(1, ln - _WINDOW), min(n, ln + _WINDOW)))

    out: list[str] = []
    total = 0
    for (rel, lines), windows in per_file.values():  # type: ignore[misc]
        for a, b in _merge(windows):
            body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(a, b + 1))
            block = f"### {rel} (lines {a}-{b})\n{body}\n"
            sep = 1 if out else 0
            if total + sep + len(block) > max_chars:
                return "\n".join(out)
            out.append(block)
            total += sep + len(block)
    return "\n".join(out)
