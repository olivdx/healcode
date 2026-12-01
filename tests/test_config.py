import pytest
from pydantic import ValidationError

from healcode.config import Settings

VALID = dict(
    jwt_secret="x" * 32,
    database_url="sqlite+aiosqlite:///:memory:",
    github_app_id=1,
    github_app_private_key="pem",
    github_oauth_client_id="cid",
    github_oauth_client_secret="csecret",
    allowed_github_org="org",
    admin_github_logins="alice",
    llm_model="anthropic:claude-sonnet-4-5",
    public_base_url="http://localhost:8000",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(__import__("os").environ):
        if name.upper() in {k.upper() for k in VALID} | {"REDIS_URL", "WORKSPACE_ROOT"}:
            monkeypatch.delenv(name, raising=False)


def make(**overrides):
    data = {**VALID, **overrides}
    data = {k: v for k, v in data.items() if v is not None}
    return Settings(_env_file=None, **data)


def test_settings_accepts_valid_values():
    s = make()
    assert s.redis_url == "redis://localhost:6379"
    assert s.admin_github_logins == ["alice"]


def test_settings_rejects_missing_jwt_secret():
    with pytest.raises(ValidationError):
        make(jwt_secret=None)


def test_settings_rejects_short_jwt_secret():
    with pytest.raises(ValidationError):
        make(jwt_secret="x" * 31)


def test_settings_parses_admin_logins_csv(monkeypatch):
    for k, v in VALID.items():
        monkeypatch.setenv(k.upper(), str(v))
    monkeypatch.setenv("ADMIN_GITHUB_LOGINS", "alice, bob")
    s = Settings(_env_file=None)
    assert s.admin_github_logins == ["alice", "bob"]


def test_private_key_escaped_newlines_are_expanded():
    s = make(github_app_private_key="-----BEGIN-----" + "\\n" + "abc" + "\\n" + "-----END-----")
    assert s.github_app_private_key == "-----BEGIN-----\nabc\n-----END-----"


def test_private_key_with_real_newlines_is_untouched():
    pem = "-----BEGIN-----\nab" + "\\n" + "cd\n-----END-----"
    assert make(github_app_private_key=pem).github_app_private_key == pem


@pytest.mark.parametrize("url", ["https://heal.example.com/", "https://heal.example.com//", "https://heal.example.com"])
def test_public_base_url_trailing_slash_stripped(url):
    assert make(public_base_url=url).public_base_url == "https://heal.example.com"
