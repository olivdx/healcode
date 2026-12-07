from types import SimpleNamespace

import pytest

from emend.fixer import llm as llm_mod
from emend.fixer import ai_config as ai_config_mod
from emend.fixer.llm import (
    EMPTY_RESPONSE_REASON, LLMEmptyResponse, LLMResult, LangChainLLM,
    ProposalError, llm_complete_with_info,
)


@pytest.mark.parametrize("model,metadata,usage,expected", [
    (
        "openai:openrouter/model",
        {"finish_reason": "length", "token_usage": {
            "prompt_tokens": 12, "completion_tokens": 4096,
            "completion_tokens_details": {"reasoning_tokens": 4096},
        }},
        None,
        ("length", 12, 4096, 4096, True),
    ),
    (
        "google_genai:gemini",
        {"finish_reason": "MAX_TOKENS"},
        {"input_tokens": 30, "output_tokens": 120,
         "output_token_details": {"reasoning": 100}},
        ("max_tokens", 30, 120, 100, True),
    ),
    (
        "anthropic:claude",
        {"stop_reason": "end_turn", "usage": {"input_tokens": 7, "output_tokens": 4}},
        None,
        ("end_turn", 7, 4, None, None),
    ),
])
async def test_provider_metadata(monkeypatch, model, metadata, usage, expected):
    class Chat:
        async def ainvoke(self, prompt):
            return SimpleNamespace(content="answer", response_metadata=metadata, usage_metadata=usage)

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda *a, **kw: Chat())
    client = LangChainLLM(model, max_tokens=4096)
    result = await client.complete_with_info("prompt")
    assert (result.finish_reason, result.input_tokens, result.output_tokens,
            result.reasoning_tokens, result.output_includes_reasoning) == expected
    assert result.text == "answer" and result.model == model
    assert result.max_output_tokens == client.max_output_tokens == 4096
    assert isinstance(result.latency_ms, int)
    assert await client.complete("prompt") == "answer"


async def test_missing_and_malformed_metadata_never_raise(monkeypatch):
    class Chat:
        async def ainvoke(self, prompt):
            return SimpleNamespace(content="ok", response_metadata={
                "finish_reason": ["bad"], "token_usage": {"completion_tokens": True,
                "completion_tokens_details": {"reasoning_tokens": "secret"}},
            }, usage_metadata={"input_tokens": "not-an-int", "output_tokens": -2})

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda *a, **kw: Chat())
    result = await LangChainLLM("openai:gpt").complete_with_info("prompt")
    assert result.text == "ok"
    assert result.finish_reason is None
    assert result.input_tokens is None and result.output_tokens is None
    assert result.reasoning_tokens is None and result.output_includes_reasoning is None


async def test_broken_metadata_property_never_raises(monkeypatch):
    class Message:
        content = "ok"

        @property
        def response_metadata(self):
            raise RuntimeError("bad metadata")

    class Chat:
        async def ainvoke(self, prompt):
            return Message()

    monkeypatch.setattr(llm_mod, "init_chat_model", lambda *a, **kw: Chat())
    result = await LangChainLLM("openai:gpt").complete_with_info("prompt")
    assert result.text == "ok" and result.finish_reason is None
    assert result.output_tokens is None


async def test_complete_only_client_is_supported():
    class Client:
        async def complete(self, prompt):
            return "OK"

    result = await llm_complete_with_info(Client(), "prompt")
    assert result.text == "OK" and result.finish_reason is None
    assert result.input_tokens is None and result.output_tokens is None
    assert result.reasoning_tokens is None and result.model is None


async def test_resolving_client_passes_through_metadata(monkeypatch):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Client:
        _timeout_s = 10
        max_output_tokens = 4096

        def configure(self, model, api_key, base_url):
            assert model == "openai:gpt-4o"

        async def complete_with_info(self, prompt):
            return LLMResult("OK", finish_reason="stop", output_tokens=3)

    async def resolve(*args):
        return ai_config_mod.LLMConfig("openai:gpt-4o")

    monkeypatch.setattr(ai_config_mod, "resolve_llm_config", resolve)
    client = ai_config_mod.ResolvingLLM(lambda: Session(), None, None, Client())
    assert client.max_output_tokens == 4096
    result = await client.complete_with_info("prompt")
    assert result.text == "OK" and result.finish_reason == "stop"
    assert await client.complete("prompt") == "OK"


def test_empty_response_preserves_exception_prefix_and_details():
    result = LLMResult("", "length", 10, 4096, 4096, "openai:gpt", 5, 4096, True)
    with pytest.raises(ProposalError) as error:
        raise LLMEmptyResponse(result)
    assert str(error.value).startswith(EMPTY_RESPONSE_REASON)
    assert "[finish_reason=length, output_tokens=4096, reasoning_tokens=4096, max_output_tokens=4096]" in str(error.value)
    assert "raise LLM_MAX_OUTPUT_TOKENS" in str(error.value)
