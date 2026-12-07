from collections.abc import Callable
from pathlib import Path

from emend.domain.paths import (
    UnsafePathError,
    apply_path_mappings,
    guarded_path,
    normalize_frame_path,
)


def make_path_resolver(
    worktree: Path, path_mappings: list[dict]
) -> Callable[[str], str | None]:
    """Build a safe raw-error-path to repo-relative-path resolver."""
    root = worktree.resolve()

    def resolve(raw_path: str) -> str | None:
        try:
            rel = apply_path_mappings(
                normalize_frame_path(raw_path), path_mappings or []
            )
            target = guarded_path(root, rel)
            if not target.is_file():
                return None
            return target.relative_to(root).as_posix()
        except (OSError, UnsafePathError, ValueError, TypeError, KeyError):
            return None

    return resolve
