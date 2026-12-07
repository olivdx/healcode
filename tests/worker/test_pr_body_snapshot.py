from uuid import UUID

from emend.fixer.llm import FixProposal
from emend.worker.job import _render_body


def test_pr_body_before_impact_note_snapshot():
    job_id = UUID("00000000-0000-0000-0000-000000000123")
    proposal = FixProposal.model_validate({
        "root_cause": "division by zero in total()",
        "summary": "divide by the number of items instead of zero",
        "edits": [{"path": "app.py", "search": "bad", "replace": "good"}],
    })
    assert _render_body(job_id, proposal, 2, "ZeroDivisionError: division by zero") == (
        "## Emend: ZeroDivisionError: division by zero\n"
        "\n"
        "### Root cause\n"
        "division by zero in total()\n"
        "\n"
        "### Summary\n"
        "divide by the number of items instead of zero\n"
        "\n"
        "Attempts: 2\n"
        "\n"
        "⚠️ Not verified by running code.\n"
        "\n"
        "This patch was produced automatically and only checked for syntax. "
        "Review it carefully before merging.\n"
        "\n"
        "Emend job: `00000000-0000-0000-0000-000000000123`"
    )
