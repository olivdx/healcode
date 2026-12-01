import hashlib

import pytest
from pydantic import ValidationError

from healcode.domain.error_event import ErrorEvent, Frame, compute_fingerprint


def _event(**kw) -> ErrorEvent:
    base = dict(
        exception_type="ValueError",
        exception_value="bad",
        frames=[Frame(filename="a.py", function="f"), Frame(filename="b.py", function="g")],
    )
    base.update(kw)
    return ErrorEvent(**base)


def test_fingerprint_uses_given_value_hashed():
    fp = compute_fingerprint(_event(fingerprint="abc"))
    assert fp == hashlib.sha256(b"abc").hexdigest()[:32]
    # same client fingerprint -> same group, regardless of frames
    assert fp == compute_fingerprint(_event(fingerprint="abc", frames=[]))
    assert fp != compute_fingerprint(_event(fingerprint="abd"))


def test_fingerprint_stable_and_ignores_non_in_app_frames():
    e1 = _event()
    e2 = _event(frames=[*e1.frames, Frame(filename="lib.py", function="h", in_app=False)])
    fp = compute_fingerprint(e1)
    assert fp == compute_fingerprint(_event())
    assert len(fp) == 32
    assert fp == compute_fingerprint(e2)


def test_event_accepts_nested_exception_and_stacktrace_shape():
    e = ErrorEvent.model_validate(
        {
            "environment": "prod",
            "exception": {"type": "KeyError", "value": "x"},
            "stacktrace": [{"filename": "a.py", "lineno": 3, "function": "f"}],
        }
    )
    assert e.exception_type == "KeyError"
    assert e.exception_value == "x"
    assert e.frames[0].lineno == 3


def test_event_round_trips_through_model_dump():
    e = _event(environment="prod", release="1", raw="trace")
    assert ErrorEvent.model_validate(e.model_dump()) == e


HOSTILE_FINGERPRINTS = [
    "x" * 307,
    "has spaces and ~tilde~ and ../dots/..",
    "a..b@{c}^d:e?f*g[h\\i",
    "refs/heads/main.lock",
    "ünïcödé-指纹",
    "-leading-dash",
    "\x00nul\x7fdel",
]


@pytest.mark.parametrize("raw", HOSTILE_FINGERPRINTS)
def test_client_fingerprint_is_always_32_lower_hex(raw):
    fp = compute_fingerprint(_event(fingerprint=raw))
    assert len(fp) == 32
    assert set(fp) <= set("0123456789abcdef")


def test_release_and_exception_type_capped_at_255():
    _event(release="r" * 255, exception_type="E" * 255)
    with pytest.raises(ValidationError):
        _event(release="r" * 256)
    with pytest.raises(ValidationError):
        _event(exception_type="E" * 256)
