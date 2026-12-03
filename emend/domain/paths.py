import re
from fnmatch import fnmatchcase
from pathlib import Path


class UnsafePathError(ValueError):
    pass


_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_DENIED_PATTERNS = [
    # secrets
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "*.p12",
    "secrets.*",
    "credentials.*",
    # lockfiles (spec §5 step 7): never hand-edited by the fixer
    "poetry.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "pipfile.lock",
    "cargo.lock",
    "go.sum",
    "composer.lock",
    "gemfile.lock",
]


def normalize_frame_path(p: str) -> str:
    p = p.replace("\\", "/")
    while "//" in p:
        p = p.replace("//", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def apply_path_mappings(p: str, mappings: list[dict]) -> str:
    for m in mappings:
        src = m["from"]
        if src and p.startswith(src):
            p = m.get("to", "") + p[len(src):]
            break
    return p.lstrip("/")


def safe_join(root: Path, rel: str) -> Path:
    # NUL is rejected up front: on POSIX ``Path.resolve`` raises a plain ValueError
    # ("embedded null byte") that callers catching UnsafePathError would not expect.
    if "\x00" in rel:
        raise UnsafePathError(f"NUL byte in path: {rel!r}")
    if rel.startswith(("/", "\\")) or _DRIVE_RE.match(rel):
        raise UnsafePathError(f"absolute or drive path not allowed: {rel!r}")
    try:
        base = root.resolve()
        target = (base / rel.replace("\\", "/")).resolve()
    except (ValueError, OSError) as exc:
        raise UnsafePathError(f"invalid path: {rel!r}") from exc
    if not target.is_relative_to(base):
        raise UnsafePathError(f"path escapes repository root: {rel!r}")
    return target


def _canonical_parts(rel: str) -> list[str]:
    parts: list[str] = []
    for seg in normalize_frame_path(rel).split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return parts


def is_denied(rel: str) -> bool:
    parts = [seg.lower() for seg in _canonical_parts(rel)]
    parts = [seg.rstrip(". ") or seg for seg in parts]
    # Alternate data streams / drive-like components are never legitimate.
    if any(":" in seg for seg in parts):
        return True
    # The whole .github/ tree (workflows, actions, dependabot, CODEOWNERS...) is CI code.
    if ".git" in parts or ".github" in parts:
        return True
    return any(fnmatchcase(seg, pat) for seg in parts for pat in _DENIED_PATTERNS)


class DeniedPathError(UnsafePathError):
    pass


def guarded_path(root: Path, rel: str) -> Path:
    """safe_join plus the denylist, evaluated on the resolved repo-relative path."""
    resolved = safe_join(root, rel)
    rel_resolved = resolved.relative_to(root.resolve()).as_posix()
    if is_denied(rel_resolved):
        raise DeniedPathError(f"path is denied: {rel!r}")
    return resolved
