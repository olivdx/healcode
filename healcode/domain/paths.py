import re
from fnmatch import fnmatch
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


def is_denied(rel: str) -> bool:
    parts = [s for s in normalize_frame_path(rel).split("/") if s]
    if ".git" in parts:
        return True
    for i in range(len(parts) - 1):
        if parts[i] == ".github" and parts[i + 1] == "workflows":
            return True
    for part in parts:
        if any(fnmatch(part, pat) for pat in _DENIED_PATTERNS):
            return True
    return False
