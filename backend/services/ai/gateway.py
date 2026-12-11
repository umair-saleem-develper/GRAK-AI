import os
import asyncio
import logging
from typing import AsyncGenerator, Dict, Any, List
from .providers.base import BaseAIProvider, AIResponse, AIStreamChunk
from .providers.gemini import GeminiProvider
from .providers.groq import GroqProvider
from .providers.openrouter import OpenRouterProvider
from .identity import apply_grak_identity
from services.security_utils import (
    format_text_llm_fail_log,
    mask_secrets,
    sanitize_error_for_client,
)

logger = logging.getLogger(__name__)

DEFAULT_TEXT_MODELS = {
    "gemini": "gemini-3.1-flash-lite",
    "groq": "llama-3.3-70b-versatile",
    "openrouter": "openrouter/free",
}


def _is_retryable_network_error(exc: Exception) -> bool:
    """True for transient network/5xx hiccups where a single brief backoff retry helps."""
    msg = str(exc or "").lower()
    if any(k in msg for k in ("401", "403", "400", "404", "api key", "unauthorized", "invalid")):
        return False
    return any(k in msg for k in ("timeout", "timed out", "connection", "502", "503", "504", "reset by peer"))


class AIGateway:
    """
    Resilient AI orchestration layer managing isolated provider initialization,
    bounded retries with backoff, automatic failover across providers, non-streaming
    recovery, and sanitized error reporting.
    Provider Order: Gemini -> Groq -> OpenRouter
    """

    def __init__(self):
        self.providers: List[BaseAIProvider] = []
        self._init_provider("Gemini", GeminiProvider)
        self._init_provider("Groq", GroqProvider)
        self._init_provider("OpenRouter", OpenRouterProvider)

    def _init_provider(self, label: str, provider_cls) -> None:
        try:
            self.providers.append(provider_cls())
        except Exception as e:
            logger.warning(f"[AIGateway] Skipping {label} provider init: {mask_secrets(e)}")

    def get_model_for_provider(self, provider_name: str) -> str:
        """Map provider name to configured non-empty model ID."""
        env_var_map = {
            "gemini": "GEMINI_MODEL",
            "groq": "GROQ_MODEL",
            "openrouter": "OPENROUTER_MODEL",
        }
        env_key = env_var_map.get(provider_name)
        env_val = (os.getenv(env_key) or "").strip() if env_key else ""
        if env_val:
            return env_val
        return DEFAULT_TEXT_MODELS.get(provider_name, DEFAULT_TEXT_MODELS["gemini"])

    async def chat(self, messages: List[Dict[str, Any]], apply_identity: bool = True) -> AIResponse:
        """Execute a synchronous chat completion with automatic failover and safe errors."""
        if not self.providers:
            logger.warning("[AIGateway] No AI text providers configured for chat().")
            raise RuntimeError(sanitize_error_for_client("missing", context="chat"))

        last_error: Exception | None = None
        prepared_messages = apply_grak_identity(messages) if apply_identity else messages

        for provider in self.providers:
            model = self.get_model_for_provider(provider.provider_name)
            for attempt in range(2):
                logger.info(
                    f"[AIGateway] Attempting chat via {provider.provider_name} ({model}) "
                    f"[attempt={attempt + 1}]"
                )
                try:
                    response = await provider.chat(messages=prepared_messages, model=model)
                    if not (getattr(response, "content", None) or "").strip():
                        raise ValueError(f"{provider.provider_name} returned empty response content")
                    return response
                except Exception as e:
                    last_error = e
                    logger.warning(format_text_llm_fail_log(provider.provider_name, model, e))
                    if attempt == 0 and _is_retryable_network_error(e):
                        await asyncio.sleep(0.5)
                        continue
                    break

        logger.error(
            f"[AIGateway] All providers failed in chat(). Last error: {mask_secrets(last_error)}"
        )
        raise RuntimeError(sanitize_error_for_client(last_error, context="chat"))

    async def stream(self, messages: List[Dict[str, Any]], apply_identity: bool = True) -> AsyncGenerator[AIStreamChunk, None]:
        """Execute a streaming chat generation with bounded retry, empty-stream failover, and chat() fallback."""
        if not self.providers:
            logger.warning("[AIGateway] No AI text providers available for stream().")
            yield AIStreamChunk(
                content=sanitize_error_for_client("missing", context="chat"),
                is_done=True,
                model="error",
                provider="none",
            )
            return

        last_error: Exception | None = None
        has_failed_previously = False
        prepared_messages = apply_grak_identity(messages) if apply_identity else messages

        for idx, provider in enumerate(self.providers):
            model = self.get_model_for_provider(provider.provider_name)
            is_fallback = has_failed_previously or (idx > 0)

            for attempt in range(2):
                logger.info(
                    f"[AIGateway] Attempting stream via {provider.provider_name} ({model}) "
                    f"[fallback={is_fallback}, attempt={attempt + 1}]"
                )
                content_yielded = False
                pending_done_chunk = None
                try:
                    stream_gen = provider.stream(messages=prepared_messages, model=model)
                    async for chunk in stream_gen:
                        if chunk.is_done:
                            if chunk.content:
                                content_yielded = True
                                chunk.provider = provider.provider_name
                                chunk.fallback = is_fallback
                                yield chunk
                                return
                            pending_done_chunk = chunk
                            continue

                        if chunk.content:
                            content_yielded = True
                            chunk.provider = provider.provider_name
                            chunk.fallback = is_fallback
                            yield chunk

                    if not content_yielded:
                        raise ValueError(f"{provider.provider_name} returned empty response stream")

                    if pending_done_chunk is not None:
                        pending_done_chunk.provider = provider.provider_name
                        pending_done_chunk.fallback = is_fallback
                        yield pending_done_chunk
                    else:
                        yield AIStreamChunk(
                            content="",
                            is_done=True,
                            model=model,
                            provider=provider.provider_name,
                            fallback=is_fallback,
                        )
                    return

                except Exception as e:
                    last_error = e
                    logger.warning(format_text_llm_fail_log(provider.provider_name, model, e))

                    if content_yielded:
                        logger.warning(
                            f"[AIGateway] {provider.provider_name} failed mid-stream after partial content."
                        )
                        yield AIStreamChunk(
                            content="\n\n[Sorry, the response was interrupted. Please try again.]",
                            is_done=True,
                            model=model,
                            provider=provider.provider_name,
                            fallback=is_fallback,
                        )
                        return

                    if attempt == 0 and _is_retryable_network_error(e):
                        await asyncio.sleep(0.5)
                        continue

                    has_failed_previously = True
                    break

        # Non-streaming chat() recovery if all streaming paths failed before yielding text
        for provider in self.providers:
            model = self.get_model_for_provider(provider.provider_name)
            try:
                logger.info(
                    f"[AIGateway] All streams failed; attempting non-streaming chat() via "
                    f"{provider.provider_name} ({model})"
                )
                resp = await provider.chat(messages=prepared_messages, model=model)
                text = (getattr(resp, "content", None) or "").strip()
                if not text:
                    raise ValueError(f"{provider.provider_name} chat returned empty response content")

                prompt_tokens = getattr(resp, "prompt_tokens", 0) or 0
                completion_tokens = getattr(resp, "completion_tokens", 0) or 0
                total_tokens = getattr(resp, "total_tokens", 0) or 0
                used_model = getattr(resp, "model", None) or model

                yield AIStreamChunk(
                    content=text,
                    is_done=False,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    model=used_model,
                    provider=provider.provider_name,
                    fallback=True,
                )
                yield AIStreamChunk(
                    content="",
                    is_done=True,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    model=used_model,
                    provider=provider.provider_name,
                    fallback=True,
                )
                return
            except NotImplementedError:
                continue
            except Exception as chat_err:
                last_error = chat_err
                logger.warning(format_text_llm_fail_log(f"{provider.provider_name}:chat", model, chat_err))

        logger.warning(f"[AIGateway] All configured AI providers failed. Last error: {mask_secrets(last_error)}")
        safe_error_msg = sanitize_error_for_client(last_error or "unavailable", context="chat")
        yield AIStreamChunk(
            content=safe_error_msg,
            is_done=True,
            model="error",
            provider="none",
        )
