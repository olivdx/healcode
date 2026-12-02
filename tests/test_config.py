import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from healcode.config import Settings

VALID = dict(
    secrets_key=Fernet.generate_key().decode(),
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


@pytest.mark.parametrize("key", [None, "not-a-fernet-key", "short"])
def test_settings_requires_valid_secrets_key(key):
    with pytest.raises(ValidationError) as exc:
        make(secrets_key=key)
    if key:
        assert key not in str(exc.value)


def test_settings_github_fields_optional():
    data = {
        k: v
        for k, v in VALID.items()
        if not k.startswith("github_")
    }
    s = Settings(_env_file=None, **data)
    assert s.github_app_id is None
    assert s.github_app_private_key is None
    assert s.github_oauth_client_id is None
    assert s.github_oauth_client_secret is None
    assert s.setup_token is None


def test_setup_token_min_length():
    assert make(setup_token="t" * 32).setup_token == "t" * 32
    with pytest.raises(ValidationError):
        make(setup_token="t" * 31)


def test_llm_tuning_defaults():
    s = make()
    assert s.llm_timeout_s == 300
    assert s.llm_max_context_chars == 60_000


def test_llm_tuning_from_env(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_S", "45.5")
    monkeypatch.setenv("LLM_MAX_CONTEXT_CHARS", "120000")
    s = make()
    assert s.llm_timeout_s == 45.5
    assert s.llm_max_context_chars == 120_000


@pytest.mark.parametrize("value", [9.9, 1800.1, 0, -1])
def test_llm_timeout_out_of_range_rejected(value):
    with pytest.raises(ValidationError):
        make(llm_timeout_s=value)


@pytest.mark.parametrize("value", [4_999, 400_001, 0])
def test_llm_max_context_chars_out_of_range_rejected(value):
    with pytest.raises(ValidationError):
        make(llm_max_context_chars=value)


@pytest.mark.parametrize("t, c", [(10, 5_000), (1800, 400_000)])
def test_llm_tuning_bounds_accepted(t, c):
    s = make(llm_timeout_s=t, llm_max_context_chars=c)
    assert (s.llm_timeout_s, s.llm_max_context_chars) == (t, c)
