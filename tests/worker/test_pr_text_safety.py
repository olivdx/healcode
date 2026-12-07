"""Untrusted error and model fields stay inside their fixed PR body slots."""

from uuid import UUID

import pytest

from emend.fixer.llm import FixProposal
from emend.worker.job import UNVERIFIED_LINE, _IMPACT_REASONS, _render_body


JOB_ID = UUID("00000000-0000-0000-0000-000000000123")
HOSTILE = [
    "![x](http://evil.example/?d=1)",
    "[click](javascript:alert(1))",
    "[click][target]",
    "[click] [target]",
    "http%3A%2F%2Fevil.example%2Fx",
    "<script>alert(1)</script>",
    "<script bad",
    "<!-- hide -->",
    "@org/admins @user #123 org/repo#9",
    "\n### Forged heading\n" + UNVERIFIED_LINE,
    "\u202eRight-to-left\u200b @\u200buser",
    "``` injected code fence",
    " \u200b\u200c\ufeff ",
    "Emend job: `00000000-0000-0000-0000-000000000000`",
    "x" * 100_000,
]


def _proposal(root_cause: str, summary: str) -> FixProposal:
    return FixProposal.model_validate({
        "root_cause": root_cause,
        "summary": summary,
        "edits": [{"path": "app.py", "search": "bad", "replace": "good"}],
    })


@pytest.mark.parametrize("field", ["heading", "root_cause", "summary"])
@pytest.mark.parametrize("raw", HOSTILE, ids=range(len(HOSTILE)))
def test_each_pr_body_field_is_single_line_and_keeps_fixed_structure(field: str, raw: str) -> None:
    title = raw if field == "heading" else "TypeError: ordinary failure"
    root = raw if field == "root_cause" else "Ordinary root cause"
    summary = raw if field == "summary" else "Ordinary summary"
    body = _render_body(JOB_ID, _proposal(root, summary), 2, title)
    lines = body.splitlines()
    assert lines[0].startswith("## Emend: ")
    assert lines[2] == "### Root cause" and lines[5] == "### Summary"
    assert lines[8] == "Attempts: 2" and lines[10] == UNVERIFIED_LINE
    assert lines[12].startswith("This patch was produced automatically")
    assert lines[14] == f"Emend job: `{JOB_ID}`"
    assert len(lines) == 15 and body.count(UNVERIFIED_LINE) == 1
    assert body.count("Emend job: `") == 1
    slot = {"heading": lines[0][len("## Emend: "):],
            "root_cause": lines[3], "summary": lines[6]}[field]
    assert slot and len(slot) <= {"heading": 200, "root_cause": 600, "summary": 1000}[field]
    assert "![" not in slot and "](" not in slot and "<script" not in slot.lower()
    assert "@user" not in slot and "@org" not in slot and "#123" not in slot
    if raw == "x" * 100_000:
        assert slot.endswith("…")


def test_cancelled_impact_reason_is_not_part_of_closed_enum() -> None:
    assert "cancelled_n/a" not in _IMPACT_REASONS
