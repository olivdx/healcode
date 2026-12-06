"""GitHub output boundaries: preserve useful text and remove active markup."""

import random
import re
import time

import pytest

from emend.domain.text_safety import sanitize_inline_text, sanitize_plain_text


BENIGN = [
    "division by zero",
    "division by zero in total()",
    "'NoneType' object has no attribute 'x'",
    "KeyError: 'id'",
    "list index out of range",
    "unsupported operand type(s) for +: 'int' and 'str'",
    "invalid literal for int() with base 10: 'abc'",
    'File "app.py", line 3, in main',
    "src/app/models.py",
    "update_user_count in billing_service",
    "A single * appears inside this sentence.",
    "A single ` appears inside this sentence.",
    "Unexpected token near line 7, column 3.",
    "The input was empty; return zero.",
]


@pytest.mark.parametrize("raw", BENIGN)
def test_benign_inline_text_is_byte_identical(raw: str) -> None:
    assert sanitize_inline_text(raw, max_len=1000) == raw


HOSTILE = [
    "![x](http://evil.example/?d=1)",
    "[click](javascript:alert(1))",
    "[click][target]",
    "[click] [target]",
    "http%3A%2F%2Fevil.example%2Fx",
    "<script>alert(1)</script>",
    "<script bad",
    "<!-- hidden -->",
    "<http://evil.example/x>",
    "ftp://evil.example/x",
    "mailto:bad@example.com",
    "bad@example.com",
    "@org/admins @user #123 org/repo#9",
    "\n### Forged heading\n⚠️ Not verified by running code.",
    "\u202eRight-to-left\u200b @\u200buser",
    "``` forged fence",
    "~~~ forged fence",
    "---",
    "===",
    "1. Forged list",
    "| Forged table",
    "Emend job: `00000000-0000-0000-0000-000000000000`",
    " \u200b\u200c\u200d\ufeff ",
]


def _assert_inert(value: str) -> None:
    lowered = value.lower()
    assert "\n" not in value and "\r" not in value
    assert "![" not in value and "](" not in value and "<script" not in lowered
    assert not re.search(r"@[\w-]|#\d+", value)
    assert not re.match(r"(?:[#>+*|\-]|\d{1,9}[.)]|={3,}|`{3,}|~{3,})", value)
    assert not value.endswith(("\\", "\u200b"))


@pytest.mark.parametrize("raw", HOSTILE)
@pytest.mark.parametrize("limit", [80, 200, 600, 1000])
def test_hostile_text_in_every_pr_field_is_inert(raw: str, limit: int) -> None:
    cleaned = sanitize_inline_text(raw, max_len=limit)
    assert cleaned and len(cleaned) <= limit
    _assert_inert(cleaned)


@pytest.mark.parametrize("marker", ["#", ">", "-", "+", "*", "1.", "|", "```", "~~~", "---", "==="])
def test_block_marker_at_start_is_neutralized(marker: str) -> None:
    cleaned = sanitize_inline_text(marker + " forged", max_len=200)
    _assert_inert(cleaned)
    assert cleaned != marker + " forged"


def test_missing_and_oversized_text_have_safe_boundaries() -> None:
    assert sanitize_inline_text("\u200b \u202e\n", max_len=80) == "(empty)"
    started = time.monotonic()
    for raw in ("x" * 100_000, "[" * 100_000, "![" * 50_000):
        cleaned = sanitize_inline_text(raw, max_len=80)
        assert len(cleaned) <= 80 and cleaned.endswith("…")
        _assert_inert(cleaned)
    assert time.monotonic() - started < 5


def test_caps_never_cut_a_neutralizer_or_escape() -> None:
    for raw in ("@user", "#123", "### forged", "1. forged", "Emend job: spoof"):
        for limit in range(1, len(raw) + 2):
            cleaned = sanitize_inline_text(raw, max_len=limit)
            assert len(cleaned) <= limit
            _assert_inert(cleaned)
            assert "\u200b…" not in cleaned


@pytest.mark.parametrize("raw", HOSTILE + [
    "x\n\nCo-authored-by: A <a@b.c>\u202e\u200b @org/admins #123",
    "x\nSigned-off-by: B <b@c.d>",
])
def test_plain_commit_text_is_one_line_and_has_no_invisible_characters(raw: str) -> None:
    cleaned = sanitize_plain_text(raw, max_len=60)
    assert "\n" not in cleaned and "\r" not in cleaned
    assert "\u202e" not in cleaned and "\u200b" not in cleaned
    assert "@org" not in cleaned and "#123" not in cleaned
    assert len(cleaned) <= 60 and not cleaned.endswith("\\")


def test_plain_commit_empty_placeholder() -> None:
    assert sanitize_plain_text(" \u200b ", max_len=60) == "(empty)"


def test_seeded_randomized_inline_text_never_leaves_active_tokens() -> None:
    rng = random.Random(20261207)
    alphabet = "abcXYZ09 ![]()<>@#`~*/+-|\\\n\t\u200b\u202e"
    payloads = ["![x](https://bad.example/x)", "@name", "#123", "<script>", "](", "```"]
    for _ in range(500):
        raw = "".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 100)))
        raw += rng.choice(payloads)
        cleaned = sanitize_inline_text(raw, max_len=80)
        _assert_inert(cleaned)
