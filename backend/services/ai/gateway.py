import os
import asyncio
import logging
from typing import AsyncGenerator, Dict, Any, List
from .providers.base import BaseAIProvider, AIResponse, AIStreamChunk
from .providers.gemini import GeminiProvider
from .providers.groq import GroqProvider
from .providers.openrouter import OpenRouterProvider
from .identity import apply_grak_identity
from services.security_utils import mask_secrets, sanitize_error_for_client

logger = logging.getLogger(__name__)


def _is_retryable_network_error(exc: Exception) -> bool:
    """True for transient network/5xx hiccups where a single brief backoff retry helps."""
    msg = str(exc or "").lower()
    if any(k in msg for k in ("401", "403", "400", "404", "api key", "unauthorized", "invalid")):
        return False
    return any(k in msg for k in ("timeout", "timed out", "connection", "502", "503", "504", "reset by peer"))


class AIGateway:
    """
    Resilient AI orchestration layer managing isolated provider initialization,
    bounded retries with backoff, automatic failover across providers, and
    sanitized error reporting.
    Provider Order: Gemini -> Groq
    """

    def __init__(self):
        self.providers: List[BaseAIProvider] = []
        self._init_provider("Gemini", GeminiProvider)
        self._init_provider("Groq", GroqProvider)

    def _init_provider(self, label: str, provider_cls) -> None:
        try:
            self.providers.append(provider_cls())
        except Exception as e:
            logger.warning(f"[AIGateway] Skipping {label} provider init: {mask_secrets(e)}")

    def get_model_for_provider(self, provider_name: str) -> str:
        """Map provider name to configured model ID."""
        mapping = {
            "gemini": os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite-preview"),
            "groq": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"),
            "openrouter": os.getenv("OPENROUTER_MODEL", "openrouter/free"),
        }
        return mapping.get(provider_name, "gemini-3.1-flash-lite-preview")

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
                    return response
                except Exception as e:
                    last_error = e
                    logger.warning(
                        f"[AIGateway] {provider.provider_name} chat failed "
                        f"(attempt {attempt + 1}): {mask_secrets(e)}"
                    )
                    if attempt == 0 and _is_retryable_network_error(e):
                        await asyncio.sleep(0.5)
                        continue
                    break

        logger.error(
            f"[AIGateway] All providers failed in chat(). Last error: {mask_secrets(last_error)}"
        )
        raise RuntimeError(sanitize_error_for_client(last_error, context="chat"))

    async def stream(self, messages: List[Dict[str, Any]], apply_identity: bool = True) -> AsyncGenerator[AIStreamChunk, None]:
        """Execute a streaming chat generation with bounded retry and automatic failover."""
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
                try:
                    stream_gen = provider.stream(messages=prepared_messages, model=model)
                    async for chunk in stream_gen:
                        if chunk.content:
                            content_yielded = True
                        chunk.provider = provider.provider_name
                        chunk.fallback = is_fallback
                        yield chunk
                    return

                except Exception as e:
                    last_error = e
                    masked = mask_secrets(e)
                    is_transient = any(
                        k in masked.lower()
                        for k in ("429", "timeout", "timed out", "connection", "rate limit", "502", "503", "504", "exhausted", "too many requests")
                    )

                    if is_transient:
                        logger.warning(f"[AIGateway] Transient stream failure with {provider.provider_name}: {masked}")
                    else:
                        logger.error(f"[AIGateway] Stream failure with {provider.provider_name}: {masked}", exc_info=True)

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

        logger.warning(f"[AIGateway] All configured AI providers failed. Last error: {mask_secrets(last_error)}")
        safe_error_msg = sanitize_error_for_client(last_error or "unavailable", context="chat")
        yield AIStreamChunk(
            content=safe_error_msg,
            is_done=True,
            model="error",
            provider="none",
        )
