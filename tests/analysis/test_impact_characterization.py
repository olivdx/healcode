"""Pin legacy impact-note rendering before sharing its sanitizer core."""

import pytest

from emend.analysis.impact import sanitize_note_text


@pytest.mark.parametrize(("raw", "expected"), [
    ("division by zero", "division by zero"),
    ("division by zero in total()", r"division by zero in total\(\)"),
    ("'NoneType' object has no attribute 'x'", "'NoneType' object has no attribute 'x'"),
    ("KeyError: 'id'", "KeyError: 'id'"),
    ("src/app/models.py", "src/app/"),
    ("snake_case identifier", r"snake\_case identifier"),
    ("A * b", r"A \* b"),
    ("Hello\nworld", "Hello world"),
    ("![x](https://evil.example/a)", ""),
    ("[click](javascript:alert(1))", ""),
    ("[label][ref]", ""),
    ("<script>bad</script>", ""),
    ("<!-- hidden --> ok", "ok"),
    ("@org/admins #123 repo#9", "@\u200borg/admins \\#\u200b123 repo\\#\u200b9"),
    ("https://evil.example/x", ""),
    ("http&#58;//evil.example/y", ""),
    ("   ", ""),
    ("```code```", r"\`\`\`code\`\`\`"),
    ("<b>safe</b>", r"\<b\>safe\</b\>"),
    ("www.evil.example", ""),
    ("x" * 10_000 + "\n@team #456", "x" * 10_000 + " @\u200bteam \\#\u200b456"),
])
def test_legacy_impact_note_text_snapshot(raw: str, expected: str) -> None:
    assert sanitize_note_text(raw) == expected
