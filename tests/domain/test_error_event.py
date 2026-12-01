from healcode.domain.error_event import ErrorEvent, Frame, compute_fingerprint


def _event(**kw) -> ErrorEvent:
    base = dict(
        exception_type="ValueError",
        exception_value="bad",
        frames=[Frame(filename="a.py", function="f"), Frame(filename="b.py", function="g")],
    )
    base.update(kw)
    return ErrorEvent(**base)


def test_fingerprint_uses_given_value():
    assert compute_fingerprint(_event(fingerprint="abc")) == "abc"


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
