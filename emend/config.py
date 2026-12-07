from functools import lru_cache
import math
import os
from pathlib import Path
from typing import Annotated

from cryptography.fernet import Fernet
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_RAW_CONTEXT_MODE = os.environ.get("CONTEXT_MODE", "window")
_RAW_RELATED_CONTEXT = os.environ.get("RELATED_CONTEXT", "off")
_RAW_IMPACT_NOTE = os.environ.get("IMPACT_NOTE", "off")
_RAW_IMPACT_NOTE_TIMEOUT_S = os.environ.get("IMPACT_NOTE_TIMEOUT_S", "60")


def _impact_timeout(value: str) -> float | None:
    try:
        parsed = float(value.strip())
    except (ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and 10 <= parsed <= 300 else None


CONTEXT_MODE = _RAW_CONTEXT_MODE.strip().lower()
if CONTEXT_MODE not in {"window", "function"}:
    CONTEXT_MODE = "window"
RELATED_CONTEXT = _RAW_RELATED_CONTEXT.strip().lower()
IMPACT_NOTE = _RAW_IMPACT_NOTE.strip().lower()
if IMPACT_NOTE not in {"off", "on"}:
    IMPACT_NOTE = "off"
IMPACT_NOTE_TIMEOUT_S = _impact_timeout(_RAW_IMPACT_NOTE_TIMEOUT_S) or 60.0


def related_layers(value: str | None = None) -> frozenset[str]:
    """Parse the process-level related-context switch into explicit layers."""
    raw = RELATED_CONTEXT if value is None else value
    tokens = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    valid = frozenset({"usage", "deps", "class"})
    if not tokens or tokens == {"off"}:
        return frozenset()
    if "off" in tokens or not tokens <= valid:
        raise ValueError(
            "invalid RELATED_CONTEXT; valid tokens: off, usage, deps, class "
            "(off cannot be combined)"
        )
    return tokens


try:
    related_layers(RELATED_CONTEXT)
except ValueError:
    RELATED_CONTEXT = "off"


def validate_worker_config() -> None:
    """Reject all invalid worker-only switches before allocating worker resources."""
    problems: list[str] = []
    if _RAW_CONTEXT_MODE.strip().lower() not in {"window", "function"}:
        problems.append("CONTEXT_MODE must be window or function")
    try:
        related_layers(_RAW_RELATED_CONTEXT)
    except ValueError as exc:
        problems.append(str(exc))
    if _RAW_IMPACT_NOTE.strip().lower() not in {"off", "on"}:
        problems.append("IMPACT_NOTE must be off or on")
    if _impact_timeout(_RAW_IMPACT_NOTE_TIMEOUT_S) is None:
        problems.append("IMPACT_NOTE_TIMEOUT_S must be a number from 10 to 300")
    if problems:
        raise ValueError("invalid worker configuration: " + "; ".join(problems))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    jwt_secret: str = Field(min_length=32)
    secrets_key: str
    setup_token: str | None = Field(default=None, min_length=32)
    database_url: str
    redis_url: str = "redis://localhost:6379"
    github_app_id: int | None = None
    github_app_private_key: str | None = None
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: str | None = None
    allowed_github_org: str
    admin_github_logins: Annotated[list[str], NoDecode]
    llm_model: str
    llm_timeout_s: float = Field(default=300, ge=10, le=1800)
    llm_max_context_chars: int = Field(default=60_000, ge=5_000, le=400_000)
    llm_max_output_tokens: int = Field(default=4096, ge=256, le=200_000)
    workspace_root: Path = Path("var/workspaces")
    public_base_url: str

    @field_validator("admin_github_logins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("public_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("secrets_key")
    @classmethod
    def _valid_fernet_key(cls, value: str) -> str:
        try:
            Fernet(value.encode())
        except Exception:
            raise ValueError("secrets_key must be a valid Fernet key") from None
        return value

    @field_validator("github_app_private_key")
    @classmethod
    def _expand_escaped_newlines(cls, value: str | None) -> str | None:
        """Allow a single-line PEM with literal backslash-n sequences (handy in .env files)."""
        if value is not None and "\n" not in value and "\\n" in value:
            return value.replace("\\n", "\n")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
