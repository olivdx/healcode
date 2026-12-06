"""Bounded, untrusted impact notes for draft PR descriptions."""

from __future__ import annotations

import html
import re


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
    value = re.sub(r"(?<!\w)#(?=\d+\b)", "#\u200b", value)
    return _MARKDOWN_CONTROL.sub(r"\\\1", value)
