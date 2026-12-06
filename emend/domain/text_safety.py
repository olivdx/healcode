"""Output-boundary text handling for GitHub Markdown and plain text."""

from __future__ import annotations

import html
import re


# The legacy impact-note path below is intentionally byte-for-byte compatible.
_DANGEROUS_BLOCK = re.compile(
    r"<\s*(script|style|iframe|object|embed|form)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_BLOCK = re.compile(r"<\s*(script|style|iframe|object|embed|form)\b[^>]*>.*\Z",
                             re.IGNORECASE | re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]*>")
_URL = re.compile(
    r"(?i)(?<!\w)(?:[a-z][a-z0-9+.-]*://|www\.|javascript:|data:|mailto:)\S+"
    r"|(?i:(?<![\w@])(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?)"
)
_MARKDOWN_CONTROL = re.compile(r"([\\`*_{}\[\]()#+!|>~])")


def _drop_markdown_links(value: str) -> str:
    """Remove complete inline image/link constructs, including balanced URL parentheses."""
    out: list[str] = []
    i = 0
    while i < len(value):
        is_image = value.startswith("![", i)
        if is_image or value[i] == "[":
            start = i + (2 if is_image else 1)
            depth = 1
            end = start
            while end < len(value) and depth:
                if value[end] == "\\":
                    end += 2
                    continue
                if value[end] == "[":
                    depth += 1
                elif value[end] == "]":
                    depth -= 1
                end += 1
            if depth == 0 and end < len(value) and value[end] in "([":
                opening = value[end]
                closing = ")" if opening == "(" else "]"
                end += 1
                depth = 1
                while end < len(value) and depth:
                    if value[end] == "\\":
                        end += 2
                        continue
                    if value[end] == opening:
                        depth += 1
                    elif value[end] == closing:
                        depth -= 1
                    end += 1
                if depth == 0:
                    i = end
                    continue
        out.append(value[i])
        i += 1
    return "".join(out)


def _drop_markdown_links_fast(value: str) -> str:
    """Linear-time link removal for unbounded proposal strings."""
    pairs: dict[int, int] = {}
    brackets: list[int] = []
    parens: list[int] = []
    pos = 0
    while pos < len(value):
        char = value[pos]
        if char == "\\":
            pos += 2
            continue
        if char == "[":
            brackets.append(pos)
        elif char == "]" and brackets:
            pairs[brackets.pop()] = pos
        elif char == "(":
            parens.append(pos)
        elif char == ")" and parens:
            pairs[parens.pop()] = pos
        pos += 1
    out: list[str] = []
    pos = 0
    while pos < len(value):
        image = value.startswith("![", pos)
        start = pos + 1 if image else pos
        if value[start:start + 1] == "[":
            close = pairs.get(start)
            next_pos = close + 1 if close is not None else 0
            if close is not None and value[next_pos:next_pos + 1].isspace():
                while value[next_pos:next_pos + 1].isspace():
                    next_pos += 1
            if close is not None and value[next_pos:next_pos + 1] in ("(", "["):
                end = pairs.get(next_pos)
                if end is not None:
                    pos = end + 1
                    continue
        out.append(value[pos])
        pos += 1
    return "".join(out)


def sanitize_note_text(value: str) -> str:
    """Turn model text into one inert Markdown line for a GitHub PR body."""
    if not isinstance(value, str):
        raise TypeError("impact note field must be text")
    value = html.unescape(value)
    value = _HTML_COMMENT.sub(" ", value)
    value = _DANGEROUS_BLOCK.sub(" ", value)
    value = _UNCLOSED_BLOCK.sub(" ", value)
    value = _HTML_TAG.sub(" ", value)
    value = _drop_markdown_links(value)
    value = _URL.sub(" ", value)
    value = " ".join(value.split())
    value = re.sub(r"(?<!\w)@(?=[\w-])", "@\u200b", value)
    value = re.sub(r"#(?=\d+\b)", "#\u200b", value)
    return _MARKDOWN_CONTROL.sub(r"\\\1", value)


_INVISIBLE = dict.fromkeys(
    (*range(0x202A, 0x202F), *range(0x2066, 0x206A),
     *range(0x200B, 0x2010), 0xFEFF), None
)
_CONTROL = dict.fromkeys((*range(0x00, 0x20), *range(0x7F, 0xA0)), " ")
_INLINE_URL = re.compile(
    r"(?<!\w)(?:https?://|ftp://|www\.|mailto:|javascript:|data:)\S+",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"(?i)(?<![\w@])[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}\b")
_ENCODED_URL = re.compile(
    r"(?i)(?<!\w)(?:https?%3a(?:%2f){2}|ftp%3a(?:%2f){2}|mailto%3a)\S+"
)
_PARTIAL_DANGEROUS_TAG = re.compile(
    r"(?i)<\s*/?\s*(?:script|style|iframe|object|embed|form)\b[^>]*"
)
_BLOCK_MARKER = re.compile(r"^(?:[#>+*|-]|\d{1,9}[.)]|={3,})")
_FENCE = re.compile(r"`{3,}|~{3,}")


def _clean_controls(value: str) -> str:
    # Keep word boundaries when newlines and tabs are removed.
    return value.translate(_INVISIBLE).translate(_CONTROL)


def _clip(value: str, max_len: int) -> str:
    if max_len < 1:
        raise ValueError("max_len must be positive")
    if len(value) <= max_len:
        return value
    if max_len == 1:
        return "…"
    clipped = value[:max_len - 1].rstrip()
    while clipped.endswith(("\\", "\u200b")):
        clipped = clipped[:-1]
    return clipped + "…"


def sanitize_plain_text(value: str, *, max_len: int) -> str:
    """Single-line git text with no control, bidi or invisible characters."""
    if not isinstance(value, str):
        raise TypeError("plain text field must be text")
    cleaned = " ".join(_clean_controls(value).split())
    cleaned = re.sub(r"@(?=[\w-])", "＠", cleaned)
    cleaned = re.sub(r"#(?=\d)", "＃", cleaned)
    return _clip(cleaned or "(empty)", max_len)


def sanitize_inline_text(value: str, *, max_len: int) -> str:
    """One inert Markdown line, preserving punctuation that has no block meaning."""
    if not isinstance(value, str):
        raise TypeError("PR field must be text")
    value = _clean_controls(html.unescape(value))
    value = _HTML_COMMENT.sub(" ", value)
    value = _DANGEROUS_BLOCK.sub(" ", value)
    value = _UNCLOSED_BLOCK.sub(" ", value)
    value = _HTML_TAG.sub(" ", value)
    value = _PARTIAL_DANGEROUS_TAG.sub(" ", value)
    value = _drop_markdown_links_fast(value)
    value = _ENCODED_URL.sub(" ", value)
    value = _EMAIL.sub(" ", value)
    value = _INLINE_URL.sub(" ", value)
    value = " ".join(value.split())
    value = value.replace("![", "! [").replace("](", "] (")
    value = _FENCE.sub(lambda m: m.group(0)[0], value)
    value = re.sub(r"@(?=[\w-])", "@\u200b", value)
    value = re.sub(r"#(?=\d)", "#\u200b", value)
    value = re.sub(r"(?i)\bEmend job:", "Emend job\u200b:", value)
    value = re.sub(r"(?i)\bNot verified by running code\b",
                   "Not\u200b verified by running code", value)
    if _BLOCK_MARKER.match(value):
        if value[0].isdigit():
            value = re.sub(r"^(\d{1,9})([.)])", r"\1\\\2", value)
        else:
            value = "\\" + value
    value = value.rstrip("\\\u200b")
    return _clip(value or "(empty)", max_len)
