"""Deterministic scripted LLM for offline tests and demos; never contacts a provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from emend.fixer.llm import LLMResult, LLMTemporarilyUnavailable


class ScriptedLLM:
    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = iter(responses)
        self.prompts: list[str] = []
        self.max_output_tokens = 4096

    async def complete_with_info(self, prompt: str) -> LLMResult:
        self.prompts.append(prompt)
        try:
            item = next(self.responses)
        except StopIteration as exc:
            raise RuntimeError("scripted LLM responses exhausted") from exc
        if item.get("error") in {"timeout", "unavailable"}:
            kind = "timed out" if item["error"] == "timeout" else "rate limited"
            raise LLMTemporarilyUnavailable(item.get("retry_after_s", 0), kind, kind,
                                            timeout_s=300 if kind == "timed out" else None)
        text = item.get("text")
        if text is None and "proposal" in item:
            text = json.dumps(item["proposal"], sort_keys=True)
        if not isinstance(text, str):
            raise ValueError("fake response requires text or proposal")
        return LLMResult(
            text=text,
            finish_reason=item.get("finish_reason", "stop"),
            input_tokens=item.get("tokens_in", 100),
            output_tokens=item.get("tokens_out", 50),
            reasoning_tokens=item.get("tokens_reasoning", 0),
            model=item.get("model", "fake:scripted"),
            latency_ms=item.get("latency_ms", 1),
            max_output_tokens=4096,
        )


def load_script(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), dict):
        raise ValueError("fake script needs a cases object")
    return data


def responses_for(script: dict[str, Any], case_id: str, config: str,
                  repeat: int) -> list[dict[str, Any]]:
    key = f"{case_id}|{config}|{repeat}"
    responses = script.get("overrides", {}).get(key)
    if responses is None:
        responses = script["cases"].get(case_id)
    if not isinstance(responses, list) or not responses or not all(isinstance(x, dict) for x in responses):
        raise ValueError(f"fake script has no responses for {key}")
    return responses
