"""Update the patch-loop drift tripwire after reviewing the production diff."""

from pathlib import Path
import re

from evaluation.loop import production_loop_hash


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
