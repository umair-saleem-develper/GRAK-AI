import os
import asyncio
from typing import AsyncGenerator, Dict, Any, List
from openai import AsyncOpenAI
from .base import BaseAIProvider, AIResponse, AIStreamChunk, iter_async_with_timeout
from services.security_utils import normalize_api_key, mask_secrets

_DEFAULT_OR_TIMEOUT = float(os.getenv("AI_REQUEST_TIMEOUT_SECONDS", "45"))


class OpenRouterProvider(BaseAIProvider):
    def __init__(self, api_key: str = None):
        self.api_key = normalize_api_key(api_key or os.getenv("OPENROUTER_API_KEY"))
        if not self.api_key:
            raise ValueError("OpenRouter credentials missing or invalid format")

        try:
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url="https://openrouter.ai/api/v1",
                timeout=_DEFAULT_OR_TIMEOUT,
                max_retries=1,
            )
        except Exception as exc:
            raise ValueError(f"OpenRouter client initialization failed: {mask_secrets(exc)}")

    @property
    def provider_name(self) -> str:
        return "openrouter"

    async def chat(self, messages: List[Dict[str, str]], model: str, **kwargs) -> AIResponse:
        clean_msgs = [
            {"role": m.get("role", "user"), "content": m.get("content", "") or ""}
            for m in messages
        ]
        completion = await asyncio.wait_for(
            self.client.chat.completions.create(
                model=model,
                messages=clean_msgs,
                stream=False,
                **kwargs,
            ),
            timeout=_DEFAULT_OR_TIMEOUT,
        )

        choices = getattr(completion, "choices", None) or []
        if not choices:
            raise ValueError("OpenRouter returned empty choices")

        usage = getattr(completion, "usage", None)
        prompt_tokens = (getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        completion_tokens = (getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        total_tokens = (getattr(usage, "total_tokens", 0) or 0) if usage else 0

        content = (getattr(choices[0].message, "content", None) or "").strip()
        if not content:
            raise ValueError("OpenRouter returned empty response content")

        return AIResponse(
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=model,
            provider=self.provider_name,
        )

    async def stream(self, messages: List[Dict[str, str]], model: str, **kwargs) -> AsyncGenerator[AIStreamChunk, None]:
        clean_msgs = [
            {"role": m.get("role", "user"), "content": m.get("content", "") or ""}
            for m in messages
        ]
        stream = await asyncio.wait_for(
            self.client.chat.completions.create(
                model=model,
                messages=clean_msgs,
                stream=True,
                stream_options={"include_usage": True},
                **kwargs,
            ),
            timeout=_DEFAULT_OR_TIMEOUT,
        )

        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0

        has_text = False
        async for chunk in iter_async_with_timeout(stream, _DEFAULT_OR_TIMEOUT):
            choices = getattr(chunk, "choices", None) or []
            delta = getattr(choices[0], "delta", None) if choices else None
            content = (getattr(delta, "content", None) or "") if delta else ""
            if content:
                has_text = True

            if getattr(chunk, "usage", None):
                prompt_tokens = chunk.usage.prompt_tokens or 0
                completion_tokens = chunk.usage.completion_tokens or 0
                total_tokens = chunk.usage.total_tokens or 0

            yield AIStreamChunk(
                content=content,
                is_done=False,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                model=model,
                provider=self.provider_name,
            )

        if not has_text:
            raise ValueError("OpenRouter returned empty response stream")

        yield AIStreamChunk(content="", is_done=True, model=model, provider=self.provider_name)

    async def embeddings(self, text: str, model: str, **kwargs) -> List[float]:
        raise NotImplementedError()

    async def image(self, prompt: str, model: str, **kwargs) -> str:
        raise NotImplementedError()
