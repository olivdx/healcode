import hashlib
from typing import Any

from pydantic import BaseModel, Field, model_validator


class Frame(BaseModel):
    filename: str
    lineno: int | None = None
    function: str | None = None
    in_app: bool = True


class ErrorEvent(BaseModel):
    fingerprint: str | None = None
    environment: str | None = None
    release: str | None = Field(default=None, max_length=255)
    exception_type: str = Field(max_length=255)
    exception_value: str = ""
    frames: list[Frame] = Field(default_factory=list)
    raw: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _flatten_nested(cls, data: Any) -> Any:
        """Accept the nested ingest shape as well as the flat dumped shape."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        exc = data.pop("exception", None)
        if isinstance(exc, dict):
            data.setdefault("exception_type", exc.get("type"))
            if exc.get("value") is not None:
                data.setdefault("exception_value", exc["value"])
        stack = data.pop("stacktrace", None)
        if stack is not None:
            data.setdefault("frames", stack)
        return data


def compute_fingerprint(event: ErrorEvent) -> str:
    """External id of the event's group: always 32 lowercase hex chars.

    A client-supplied fingerprint is hashed rather than used verbatim, so arbitrary
    length/characters can never overflow ``external_id`` (VARCHAR(255)) or produce an
    invalid fix branch name; equal fingerprints still map to the same group.
    """
    if event.fingerprint:
        return hashlib.sha256(event.fingerprint.encode("utf-8")).hexdigest()[:32]
    in_app = [f for f in event.frames if f.in_app][-3:]
    basis = event.exception_type + "|" + "|".join(f"{f.filename}:{f.function}" for f in in_app)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
