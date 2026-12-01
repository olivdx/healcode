from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    jwt_secret: str = Field(min_length=32)
    database_url: str
    redis_url: str = "redis://localhost:6379"
    github_app_id: int
    github_app_private_key: str
    github_oauth_client_id: str
    github_oauth_client_secret: str
    allowed_github_org: str
    admin_github_logins: Annotated[list[str], NoDecode]
    llm_model: str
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

    @field_validator("github_app_private_key")
    @classmethod
    def _expand_escaped_newlines(cls, value: str) -> str:
        """Allow a single-line PEM with literal backslash-n sequences (handy in .env files)."""
        if "\n" not in value and "\\n" in value:
            return value.replace("\\n", "\n")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
