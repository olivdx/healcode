"""Classification of transient provider errors and the no-retry construction kwargs."""

import asyncio

import httpx
import pytest

from emend.fixer import llm as llm_mod
from emend.fixer.llm import (
    LangChainLLM,
    LLMTemporarilyUnavailable,
    _no_retry_kwargs,
    _provider_of,
    classify_llm_error,
    parse_retry_after,
)

GOOGLE_429 = (
    "429 You exceeded your current quota, please check your plan and billing details. "
    'Please retry in 45.4s. [violations {\n  quota_metric: "generate_content_free_tier"\n}\n'
    ", retry_delay {\n  seconds: 45\n}\n]"
)


def _httpx_response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        headers=headers or {},
        request=httpx.Request("POST", "https://llm.invalid/v1"),
    )


def _google_429():
    from google.api_core.exceptions import ResourceExhausted

    return ResourceExhausted(GOOGLE_429)


def _google_503():
    from google.api_core.exceptions import ServiceUnavailable

    return ServiceUnavailable(
        "The model is overloaded. Please try again later.\nfull body line 2"
    )


def _anthropic_529():
    pytest.importorskip("anthropic")
    from anthropic._exceptions import OverloadedError  # not re-exported in 0.72

    return OverloadedError(
        "Overloaded", response=_httpx_response(529), body={"type": "overloaded_error"}
    )


def _openai_429():
    openai = pytest.importorskip("openai")
    return openai.RateLimitError(
        "Rate limit reached",
        response=_httpx_response(429, {"retry-after": "12"}),
        body=None,
    )


def _openai_503():
    openai = pytest.importorskip("openai")
    return openai.InternalServerError(
        "Service Unavailable", response=_httpx_response(503), body=None
    )


class _Plain503(Exception):
    status_code = 503


@pytest.mark.parametrize(
    "make, kind, retry_after, name",
    [
        (_google_429, "rate limited", 45.4, "ResourceExhausted"),
        (_google_503, "provider overloaded", None, "ServiceUnavailable"),
        (_anthropic_529, "provider overloaded", None, "OverloadedError"),
        (_openai_429, "rate limited", 12.0, "RateLimitError"),
        (_openai_503, "provider overloaded", None, "InternalServerError"),
        (lambda: TimeoutError(), "timed out", None, "TimeoutError"),
        (lambda: asyncio.TimeoutError(), "timed out", None, "TimeoutError"),
        (lambda: _Plain503("busy"), "provider overloaded", None, "_Plain503"),
    ],
)
def test_classifies_transient_errors(make, kind, retry_after, name):
    out = classify_llm_error(make())
    assert isinstance(out, LLMTemporarilyUnavailable)
    assert out.kind == kind
    assert out.retry_after_s == (pytest.approx(retry_after) if retry_after else None)
    assert out.reason.startswith(f"{kind} ({name}")
    assert len(out.reason) <= 200 and "\n" not in out.reason


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("bad"),
        KeyError("k"),
        RuntimeError("500 internal"),
        type("E", (Exception,), {"status_code": 400})(),
    ],
)
def test_unrelated_errors_are_not_transient(exc):
    assert classify_llm_error(exc) is None


def test_walks_cause_and_context_chain():
    try:
        try:
            raise _google_429()
        except Exception as inner:
            raise RuntimeError("wrapped by a library") from inner
    except RuntimeError as outer:
        out = classify_llm_error(outer)
    assert out is not None and out.kind == "rate limited" and out.retry_after_s == 45.4
    assert "ResourceExhausted" in out.reason

    try:
        try:
            raise TimeoutError()
        except TimeoutError:
            raise ValueError("during handling")
    except ValueError as outer:
        assert classify_llm_error(outer).kind == "timed out"


def test_grpc_style_code_method_and_status_strings():
    class Code:
        name = "RESOURCE_EXHAUSTED"

    class RpcLike(Exception):
        def code(self):
            return Code()

    class StatusStr(Exception):
        status = "UNAVAILABLE"

    assert classify_llm_error(RpcLike()).kind == "rate limited"
    assert classify_llm_error(StatusStr()).kind == "provider overloaded"


def test_reason_is_first_line_capped_and_redacted():
    from google.api_core.exceptions import ServiceUnavailable

    key = "AIza" + "S" * 35
    exc = ServiceUnavailable(
        f"overloaded key={key} sk-{'a' * 20} Bearer abc.def "
        + "x" * 500
        + "\nsecret body"
    )
    out = classify_llm_error(exc)
    assert (
        key not in out.reason
        and "sk-aaaa" not in out.reason
        and "abc.def" not in out.reason
    )
    assert "secret body" not in out.reason and len(out.reason) <= 200


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Please retry in 45.4s.", 45.4),
        ("please RETRY IN 3s", 3.0),
        ("retry_delay {\n  seconds: 45\n}", 45.0),
        ("retry_delay { seconds: 7 nanos: 500000000 }", 7.5),
        ("nothing here", None),
    ],
)
def test_parse_retry_after(text, expected):
    assert parse_retry_after(text) == (pytest.approx(expected) if expected else None)


def test_retry_after_header_wins_and_bad_header_is_ignored():
    class WithResp(Exception):
        status_code = 429

        def __init__(self, headers):
            super().__init__("Too Many Requests")
            self.response = _httpx_response(429, headers)

    assert classify_llm_error(WithResp({"Retry-After": "30"})).retry_after_s == 30.0
    assert (
        classify_llm_error(
            WithResp({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        ).retry_after_s
        is None
    )


@pytest.mark.parametrize(
    "model, provider, kwargs",
    [
        ("google_genai:gemini-2.5-flash", "google_genai", {"max_retries": 1}),
        ("anthropic:claude-sonnet-4-5", "anthropic", {"max_retries": 0}),
        ("openai:gpt-4o-mini", "openai", {"max_retries": 0}),
        ("claude-sonnet-4-5", "anthropic", {"max_retries": 0}),
        ("gpt-4o", "openai", {"max_retries": 0}),
        ("ollama:llama3", "ollama", {}),
        ("m", None, {}),
    ],
)
def test_no_retry_kwargs_by_provider(model, provider, kwargs):
    assert _provider_of(model) == provider
    assert _no_retry_kwargs(provider) == kwargs


async def test_complete_passes_no_retry_kwargs_and_propagates_other_errors(monkeypatch):
    seen = []

    class Chat:
        async def ainvoke(self, prompt):
            raise ValueError("schema problem")

    def fake_init(model, **kwargs):
        seen.append((model, kwargs))
        return Chat()

    monkeypatch.setattr(llm_mod, "init_chat_model", fake_init)
    with pytest.raises(ValueError, match="schema problem"):
        await LangChainLLM("anthropic:claude-x").complete("p")
    assert seen == [("anthropic:claude-x", {"max_retries": 0, "timeout": 120})]


async def test_complete_raises_temporarily_unavailable_without_chain(monkeypatch):
    class Chat:
        async def ainvoke(self, prompt):
            raise _google_429()

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda model, **kw: Chat())
    with pytest.raises(LLMTemporarilyUnavailable) as ei:
        await LangChainLLM("x:y").complete("p")
    assert ei.value.retry_after_s == 45.4
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


@pytest.mark.parametrize(
    "model",
    ["google_genai:gemini-2.5-flash", "anthropic:claude-x", "openai:gpt-4o", "gpt-4o"],
)
async def test_provider_timeout_kwarg_matches_timeout_s(monkeypatch, model):
    seen = []

    class Chat:
        async def ainvoke(self, prompt):
            return type("M", (), {"content": "ok"})()

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda m, **kw: seen.append(kw) or Chat())
    await LangChainLLM(model, timeout_s=300).complete("p")
    assert seen[0]["timeout"] == 300 and "max_retries" in seen[0]


@pytest.mark.parametrize(
    "cls_path, kwargs",
    [
        ("langchain_google_genai.ChatGoogleGenerativeAI", {"google_api_key": "k", "model": "gemini-2.5-flash"}),
        ("langchain_anthropic.ChatAnthropic", {"api_key": "k", "model": "claude-x"}),
        ("langchain_openai.ChatOpenAI", {"api_key": "k", "model": "gpt-4o"}),
    ],
)
def test_timeout_kwarg_is_accepted_by_installed_integrations(cls_path, kwargs):
    import importlib

    mod, name = cls_path.rsplit(".", 1)
    cls = getattr(importlib.import_module(mod), name)
    chat = cls(**kwargs, timeout=234, max_retries=1)
    got = (
        getattr(chat, "timeout", None)
        or getattr(chat, "default_request_timeout", None)
        or getattr(chat, "request_timeout", None)
    )
    assert got == 234


@pytest.mark.parametrize(
    "model", ["gemini-2.5-flash", "google_vertexai:gemini-2.5-flash", "ollama:llama3"]
)
def test_warns_once_for_provider_without_retry_disabling(model, caplog):
    with caplog.at_level("WARNING", logger="emend.fixer.llm"):
        LangChainLLM(model)
    warns = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warns) == 1 and model in warns[0].getMessage()


@pytest.mark.parametrize(
    "model", ["google_genai:gemini-2.5-flash", "anthropic:claude-x", "openai:gpt-4o", "gpt-4o"]
)
def test_no_warning_for_covered_providers(model, caplog):
    with caplog.at_level("WARNING", logger="emend.fixer.llm"):
        LangChainLLM(model)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_warning_is_not_repeated_per_call(monkeypatch, caplog):
    class Chat:
        async def ainvoke(self, prompt):
            return type("M", (), {"content": "ok"})()

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda m, **kw: Chat())
    with caplog.at_level("WARNING", logger="emend.fixer.llm"):
        llm = LangChainLLM("gemini-x")
        await llm.complete("a")
        await llm.complete("b")
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


async def test_transient_error_has_no_context_and_carries_timeout(monkeypatch):
    class Chat:
        async def ainvoke(self, prompt):
            await asyncio.sleep(1)

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda m, **kw: Chat())
    with pytest.raises(LLMTemporarilyUnavailable) as ei:
        await LangChainLLM("x:y", timeout_s=0.01).complete("p")
    assert ei.value.__cause__ is None and ei.value.__suppress_context__ is True
    assert ei.value.timeout_s == 0.01
    assert "timed out after 0.01s" in str(ei.value)
