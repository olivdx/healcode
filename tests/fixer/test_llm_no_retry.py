"""Transport-level proof that LangChainLLM makes exactly one request per ``complete``.

A local insecure gRPC server stands in for generativelanguage.googleapis.com; the
gapic transport's channel factory is patched to dial it. Everything above the socket
(langchain tenacity, gapic/api_core retry, grpc.aio) is the real installed code.
"""

import asyncio

import grpc
import pytest

pytest.importorskip("langchain_google_genai")

from healcode.fixer import llm as llm_mod  # noqa: E402
from healcode.fixer.llm import LangChainLLM, LLMTemporarilyUnavailable  # noqa: E402

_SERVICE = "google.ai.generativelanguage.v1beta.GenerativeService"


@pytest.fixture
async def fake_gemini(monkeypatch):
    """Yields a dict whose "calls" counts GenerateContent requests (each one: 503)."""
    from google.api_core import grpc_helpers_async

    state = {
        "calls": 0,
        "status": grpc.StatusCode.UNAVAILABLE,
        "details": "The model is overloaded. Please try again later.",
    }

    async def generate_content(request: bytes, context: grpc.aio.ServicerContext):
        state["calls"] += 1
        await context.abort(state["status"], state["details"])

    server = grpc.aio.server()
    server.add_generic_rpc_handlers(
        (
            grpc.method_handlers_generic_handler(
                _SERVICE,
                {
                    "GenerateContent": grpc.unary_unary_rpc_method_handler(
                        generate_content
                    )
                },
            ),
        )
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    def create_channel(target, **kwargs):
        return grpc.aio.insecure_channel(f"127.0.0.1:{port}")

    monkeypatch.setattr(grpc_helpers_async, "create_channel", create_channel)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setattr(llm_mod, "init_chat_model", None)  # the real langchain factory
    try:
        yield state
    finally:
        await server.stop(None)


async def test_google_genai_single_503_makes_exactly_one_request(fake_gemini):
    llm = LangChainLLM("google_genai:gemini-2.5-flash", timeout_s=20)
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(LLMTemporarilyUnavailable) as ei:
        await llm.complete("hello")
    assert fake_gemini["calls"] == 1
    assert loop.time() - start < 5  # no backoff sleeps
    assert ei.value.kind == "provider overloaded"
    assert ei.value.retry_after_s is None
    assert "test-key-not-real" not in ei.value.reason


async def test_google_genai_429_is_one_request_with_retry_after(fake_gemini):
    fake_gemini["status"] = grpc.StatusCode.RESOURCE_EXHAUSTED
    fake_gemini["details"] = "You exceeded your current quota. Please retry in 45.4s."
    llm = LangChainLLM("google_genai:gemini-2.5-flash", timeout_s=20)
    with pytest.raises(LLMTemporarilyUnavailable) as ei:
        await llm.complete("hello")
    assert fake_gemini["calls"] == 1
    assert ei.value.kind == "rate limited"
    assert ei.value.retry_after_s == pytest.approx(45.4)


async def test_google_genai_default_construction_does_retry(fake_gemini):
    """Control: without HealCode's settings the same 503 is retried (the test bites)."""
    from langchain.chat_models import init_chat_model

    chat = init_chat_model("google_genai:gemini-2.5-flash")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(chat.ainvoke("hello"), timeout=2.5)
    assert fake_gemini["calls"] >= 2


async def test_google_genai_max_retries_alone_still_retries_in_gapic(fake_gemini):
    """Control: tenacity max_retries=1 is not enough; api_core's own Retry kicks in."""
    from langchain.chat_models import init_chat_model

    chat = init_chat_model("google_genai:gemini-2.5-flash", max_retries=1)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(chat.ainvoke("hello"), timeout=2.5)
    assert fake_gemini["calls"] >= 2
