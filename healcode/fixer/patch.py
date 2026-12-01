import difflib
from pathlib import Path

from pydantic import BaseModel

from healcode.domain.paths import UnsafePathError, guarded_path


class PatchError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Edit(BaseModel):
    path: str
    search: str
    replace: str


def _read_text(target: Path, rel: str) -> str:
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise PatchError(f"{rel}: cannot read file ({exc.__class__.__name__})") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError(f"{rel}: file is not valid UTF-8") from exc


def _count_changed_lines(old: str, new: str) -> int:
    diff = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True))
    return sum(
        1
        for line in diff
        if line[:1] in ("+", "-") and not line.startswith(("+++", "---"))
    )


def apply_edits(
    worktree: Path, edits: list[Edit], max_files: int, max_diff_lines: int
) -> list[str]:
    root = worktree.resolve()
    originals: dict[str, str | None] = {}  # rel -> original text (None = new file)
    contents: dict[str, str] = {}
    targets: dict[str, Path] = {}

    for edit in edits:
        if "\x00" in edit.search or "\x00" in edit.replace:
            raise PatchError(f"{edit.path}: NUL byte in edit")
        if edit.search == edit.replace:
            raise PatchError(f"{edit.path}: edit makes no change")
        try:
            target = guarded_path(root, edit.path)
        except UnsafePathError as exc:
            raise PatchError(str(exc)) from exc
        rel = target.relative_to(root).as_posix()
        if rel in ("", "."):
            raise PatchError(f"{edit.path!r}: path is the repository root")

        if rel not in contents:
            if target.is_symlink() or (root / edit.path.replace("\\", "/")).is_symlink():
                raise PatchError(f"{rel}: refusing to write through a symlink")
            if target.is_dir():
                raise PatchError(f"{rel}: path is a directory")
            if edit.search == "":
                if target.exists():
                    raise PatchError(f"{rel}: file already exists")
                originals[rel] = None
                contents[rel] = ""
            else:
                if not target.is_file():
                    raise PatchError(f"{rel}: file not found")
                text = _read_text(target, rel)
                originals[rel] = text
                contents[rel] = text
            targets[rel] = target
            if len(contents) > max_files:
                raise PatchError(f"too many files changed (max {max_files})")
        elif edit.search == "":
            raise PatchError(f"{rel}: cannot create a file that is already being edited")

        if edit.search == "":
            contents[rel] = edit.replace
        else:
            count = contents[rel].count(edit.search)
            if count == 0:
                raise PatchError(f"{rel}: search text not found")
            if count > 1:
                raise PatchError(f"{rel}: search text matches {count} times, must be unique")
            contents[rel] = contents[rel].replace(edit.search, edit.replace, 1)

    total = 0
    for rel, new in contents.items():
        total += _count_changed_lines(originals[rel] or "", new)
        if total > max_diff_lines:
            raise PatchError(f"diff too large (max {max_diff_lines} changed lines)")

    for rel, new in contents.items():
        target = targets[rel]
        if originals[rel] is None:
            target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(new)

    return list(contents.keys())
