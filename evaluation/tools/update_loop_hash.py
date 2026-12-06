"""Update the patch-loop drift tripwire after reviewing the production diff."""

import ast
import hashlib
from pathlib import Path
import re


def production_loop_hash() -> str:
    """Read the method source without importing the production worker."""
    job_file = Path(__file__).resolve().parents[2] / "emend" / "worker" / "job.py"
    source = job_file.read_text(encoding="utf-8")
    tree = ast.parse(source)
    method = next(
        node for parent in tree.body if isinstance(parent, ast.ClassDef)
        and parent.name == "_JobRun" for node in parent.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_patch_loop"
    )
    lines = source.splitlines(keepends=True)
    method_source = "".join(lines[method.lineno - 1:method.end_lineno])
    normalized = re.sub(r"\s+", " ", method_source).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()


def update_hash_file(target: Path) -> str:
    source = target.read_text(encoding="utf-8")
    replacement = f'PRODUCTION_PATCH_LOOP_SHA256 = "{production_loop_hash()}"'
    updated, count = re.subn(
        r'PRODUCTION_PATCH_LOOP_SHA256 = "[0-9a-f]{64}"', replacement, source
    )
    if count != 1:
        raise RuntimeError("expected one patch-loop hash constant")
    target.write_text(updated, encoding="utf-8")
    return replacement


def main() -> None:
    target = Path(__file__).resolve().parents[1] / "loop.py"
    replacement = update_hash_file(target)
    print(replacement)


if __name__ == "__main__":
    main()
