import logging
import os
import time
from dataclasses import dataclass, field

import openai
from openai import OpenAI

log = logging.getLogger("llm")


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cost: float = 0.0      # USD, OpenRouter считает сам
    latency: float = 0.0   # секунды


@dataclass
class Response:
    content: str | None
    tool_calls: list = field(default_factory=list)
    reasoning: str | None = None
    usage: Usage = field(default_factory=Usage)
    raw_message: dict | None = None
    model: str = ""          # какая модель на самом деле ответила
    fallback: bool = False   # True, если основная модель не ответила и ответила запасная


class LLM:
    def __init__(
        self,
        model: str,
        reasoning: str | None = None,  # None | "off" | "low" | "medium" | "high"
        temperature: float | None = None,
        max_tokens: int | None = 1500,  # жёсткий потолок ответа (включая reasoning)
        base_url: str = "https://openrouter.ai/api/v1",
        api_key: str | None = None,
        timeout: float = 60,    # секунд на один запрос
        max_retries: int = 3,   # повторы SDK при таймауте, 429 и 5xx
    ):
        self.model = model
        self.reasoning = reasoning
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.client = OpenAI(
            base_url=base_url,
            api_key=api_key or os.environ["OPENROUTER_API_KEY"],
            timeout=timeout,
            max_retries=max_retries,
        )

    def generate(self, messages: list[dict], tools: list | None = None) -> Response:
        # OpenRouter-специфичные параметры
        extra = {"usage": {"include": True}}
        if self.reasoning == "off":
            extra["reasoning"] = {"enabled": False}
        elif self.reasoning:
            extra["reasoning"] = {"effort": self.reasoning}

        kwargs = {}
        if tools:
            kwargs["tools"] = tools
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        if self.max_tokens:
            kwargs["max_tokens"] = self.max_tokens

        t0 = time.perf_counter()
        r = self.client.chat.completions.create(
            model=self.model, messages=messages, extra_body=extra, **kwargs
        )
        latency = time.perf_counter() - t0

        msg = r.choices[0].message
        u = r.usage
        details = getattr(u, "completion_tokens_details", None)
        usage = Usage(
            prompt_tokens=u.prompt_tokens,
            completion_tokens=u.completion_tokens,
            reasoning_tokens=(getattr(details, "reasoning_tokens", 0) or 0) if details else 0,
            cost=getattr(u, "cost", 0.0) or 0.0,
            latency=latency,
        )
        return Response(
            content=msg.content,
            tool_calls=msg.tool_calls or [],
            reasoning=getattr(msg, "reasoning", None),
            usage=usage,
            raw_message=msg.model_dump(exclude_none=True),
            model=self.model,
        )


class FallbackLLM:
    """Сначала основная модель с коротким таймаутом; если она не ответила — запасная.

    Зачем: у Qwen бывают хвосты задержки (до 41 с на ответ), а со стандартными
    таймаутом 60 с и 3 повторами пациент в худшем случае ждал бы ~4 минуты.
    Переключаемся только на сбоях провайдера; ошибка в самом запросе (400)
    у запасной модели повторилась бы, поэтому её пробрасываем.
    """
    RETRYABLE = (openai.APITimeoutError, openai.APIConnectionError,
                 openai.RateLimitError, openai.InternalServerError)

    def __init__(self, primary: LLM, fallback: LLM):
        self.primary = primary
        self.fallback = fallback

    def generate(self, messages: list[dict], tools: list | None = None) -> Response:
        t0 = time.perf_counter()
        try:
            return self.primary.generate(messages, tools)
        except self.RETRYABLE as e:
            lost = time.perf_counter() - t0
            log.warning("%s failed after %.1fs (%s), falling back to %s",
                        self.primary.model, lost, type(e).__name__, self.fallback.model)
        r = self.fallback.generate(messages, tools)
        r.fallback = True
        r.usage.latency += lost  # пациент ждал и неудачную попытку
        return r