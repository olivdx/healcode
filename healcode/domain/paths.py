import re
from fnmatch import fnmatchcase
from pathlib import Path


class UnsafePathError(ValueError):
    pass


_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_DENIED_PATTERNS = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "*.p12",
    "secrets.*",
    "credentials.*",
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
    if rel.startswith(("/", "\\")) or _DRIVE_RE.match(rel):
        raise UnsafePathError(f"absolute or drive path not allowed: {rel!r}")
    base = root.resolve()
    target = (base / rel.replace("\\", "/")).resolve()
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
    if ".git" in parts:
        return True
    for i in range(len(parts) - 1):
        if parts[i] == ".github" and parts[i + 1] == "workflows":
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
