"""Keep local documentation links and the config table in sync with the tree."""

import ast
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / "README.md", *sorted((ROOT / "architecture").glob("*.md"))]
LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
CONFIG_ROW = re.compile(r"^\|\s*`([A-Z][A-Z0-9_]*)`\s*\|")


def test_relative_markdown_links_resolve_to_files() -> None:
    missing: list[str] = []
    for doc in DOCS:
        for target in LINK.findall(doc.read_text(encoding="utf-8")):
            address = target.split(maxsplit=1)[0].strip("<>")
            parsed = urlsplit(address)
            if parsed.scheme or address.startswith(("#", "//")):
                continue
            resolved = (doc.parent / unquote(parsed.path)).resolve()
            if not resolved.is_file():
                missing.append(f"{doc.relative_to(ROOT)}: {target}")
    assert missing == []


def test_operations_config_table_matches_config_module() -> None:
    source = (ROOT / "emend" / "config.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    settings = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "Settings"
    )
    fields = {
        node.target.id.upper() for node in settings.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    module_reads = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "environ"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "os"
    }
    expected = fields | module_reads
    operations = (ROOT / "architecture" / "operations.md").read_text(encoding="utf-8")
    section = operations.split("## Configuration\n", 1)[1].split("\n## ", 1)[0]
    listed = [match.group(1) for line in section.splitlines()
              if (match := CONFIG_ROW.match(line))]
    assert len(listed) == len(set(listed)), "duplicate configuration row"
    assert set(listed) == expected
