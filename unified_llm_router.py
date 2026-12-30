from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Generator

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError

logger = logging.getLogger("unified_llm_router")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


@dataclass
class RoutePolicy:
    models: list[str]
    timeout_s: float = 30.0
    max_retries_per_model: int = 2
    base_backoff_s: float = 0.8


@dataclass
class CallResult:
    model: str
    content: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)


class UnifiedLLMRouter:
    """
    Production-ready OpenAI-compatible multi-model router with exponential backoff,
    cross-family failover (Claude / GPT / Gemini / DeepSeek), and token usage logging.
    Works seamlessly with NextRouter, OpenRouter, or self-hosted LiteLLM / Higress.
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        self.base_url = base_url or os.environ["NEXTROUTER_BASE_URL"]
        self.api_key = api_key or os.environ["NEXTROUTER_API_KEY"]
        self.client = OpenAI(base_url=self.base_url, api_key=self.api_key, max_retries=0)

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        if isinstance(exc, (RateLimitError, APITimeoutError, APIConnectionError)):
            return True
        if isinstance(exc, APIStatusError) and exc.status_code in (408, 429, 500, 502, 503, 504):
            return True
        return False

    def chat(
        self,
        messages: list[dict[str, Any]],
        policy: RoutePolicy,
        temperature: float = 0.2,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> CallResult:
        attempts: list[dict[str, Any]] = []
        for model_id in policy.models:
            for attempt_idx in range(1, policy.max_retries_per_model + 1):
                t0 = time.perf_counter()
                try:
                    kwargs: dict[str, Any] = {
                        "model": model_id,
                        "messages": messages,
                        "temperature": temperature,
                        "timeout": policy.timeout_s,
                    }
                    if tools:
                        kwargs["tools"] = tools
                    if response_format:
                        kwargs["response_format"] = response_format

                    resp = self.client.chat.completions.create(**kwargs)
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    msg = resp.choices[0].message
                    usage = resp.usage
                    return CallResult(
                        model=model_id,
                        content=msg.content or "",
                        latency_ms=latency_ms,
                        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                        attempts=attempts,
                    )
                except Exception as exc:
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    retryable = self._is_retryable(exc)
                    attempts.append(
                        {
                            "model": model_id,
                            "attempt": attempt_idx,
                            "latency_ms": latency_ms,
                            "retryable": retryable,
                            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                        }
                    )
                    if not retryable:
                        break
                    if attempt_idx < policy.max_retries_per_model:
                        time.sleep(policy.base_backoff_s * (2 ** (attempt_idx - 1)))

        raise RuntimeError(f"All candidate models failed: {attempts}")

    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        policy: RoutePolicy,
        temperature: float = 0.2,
    ) -> Generator[str, None, None]:
        last_err: Exception | None = None
        for model_id in policy.models:
            emitted = False
            try:
                stream = self.client.chat.completions.create(
                    model=model_id,
                    messages=messages,
                    temperature=temperature,
                    stream=True,
                    timeout=policy.timeout_s,
                )
                for chunk in stream:
                    delta = chunk.choices[0].delta.content if chunk.choices else None
                    if delta:
                        emitted = True
                        yield delta
                return
            except Exception as exc:
                last_err = exc
                if emitted:
                    raise
                logger.warning("stream failover from %s due to %s", model_id, exc)
                continue
        raise RuntimeError(f"Streaming failover exhausted: {last_err}")


if __name__ == "__main__":
    router = UnifiedLLMRouter()
    policy = RoutePolicy(
        models=["claude-sonnet-4-5", "gpt-5", "gemini-2.5-pro", "deepseek-chat"],
        timeout_s=25.0,
    )
    res = router.chat(
        messages=[
            {"role": "system", "content": "You are a concise enterprise AI architect."},
            {"role": "user", "content": "List 3 production best practices for multi-LLM gateways."},
        ],
        policy=policy,
    )
    print(f"[Model] {res.model} | {res.latency_ms}ms | Tokens {res.prompt_tokens}/{res.completion_tokens}")
    print(res.content)
