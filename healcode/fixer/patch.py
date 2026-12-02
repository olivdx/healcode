import difflib
import os
import re
import stat
import tempfile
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


def _default_file_mode() -> int:
    # Read once at import time (os.umask can only be read by setting it).
    old = os.umask(0o022)
    os.umask(old)
    return 0o666 & ~old


_NEW_FILE_MODE = _default_file_mode()


def _read_text(target: Path, rel: str) -> str:
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise PatchError(f"{rel}: cannot read file ({exc.__class__.__name__})") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchError(f"{rel}: file is not valid UTF-8") from exc


_BARE_LF_RE = re.compile(r"(?<!\r)\n")


def _to_crlf(text: str) -> str:
    """Convert bare LF to CRLF, leaving existing CRLF untouched."""
    return _BARE_LF_RE.sub("\r\n", text)


def _count_changed_lines(old: str, new: str) -> int:
    diff = list(
        difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True))
    )
    # The first two lines are the ---/+++ file headers; everything else starting
    # with +/- is a real added/removed line (even if its content begins with ++/--).
    return sum(1 for line in diff[2:] if line[:1] in ("+", "-"))


def _write_atomic(target: Path, new: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".healcode-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except FileNotFoundError:
            mode = _NEW_FILE_MODE
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
            lexical = os.path.normpath(os.path.join(root, edit.path.replace("\\", "/")))
            if os.path.normcase(lexical) != os.path.normcase(str(target)):
                raise PatchError(f"{rel}: path passes through a symlink")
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
            if originals[rel] is None:
                for anc in target.parents:
                    if anc == root or not anc.is_relative_to(root):
                        break
                    if anc.exists() and not anc.is_dir():
                        raise PatchError(f"{rel}: parent {anc.name!r} is not a directory")
            if len(contents) > max_files:
                raise PatchError(f"too many files changed (max {max_files})")
        elif edit.search == "":
            raise PatchError(f"{rel}: cannot create a file that is already being edited")

        if edit.search == "":
            contents[rel] = edit.replace
        else:
            search, replace = edit.search, edit.replace
            count = contents[rel].count(search)
            original = originals[rel]
            if count == 0 and original is not None and "\r\n" in original:
                # build_context strips \r, so LLM edits arrive with LF endings. The
                # literal search is tried first so mixed-ending files still match.
                crlf_search = _to_crlf(search)
                if crlf_search != search:
                    search, replace = crlf_search, _to_crlf(replace)
                    count = contents[rel].count(search)
            if count == 0:
                raise PatchError(f"{rel}: search text not found")
            if count > 1:
                raise PatchError(f"{rel}: search text matches {count} times, must be unique")
            contents[rel] = contents[rel].replace(search, replace, 1)

    paths = list(contents)
    for a in paths:
        if any(b.startswith(a + "/") for b in paths):
            raise PatchError(f"{a}: conflicts with another edited path inside it")

    total = 0
    for rel, new in contents.items():
        total += _count_changed_lines(originals[rel] or "", new)
        if total > max_diff_lines:
            raise PatchError(f"diff too large (max {max_diff_lines} changed lines)")

    try:
        for rel, new in contents.items():
            target = targets[rel]
            if originals[rel] is None:
                target.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(target, new)
    except OSError as exc:
        raise PatchError(f"write failed: {exc.__class__.__name__}") from exc

    return list(contents.keys())
