import os
import asyncio
import logging
from typing import AsyncGenerator, Dict, Any, List
from .base import BaseAIProvider, AIResponse, AIStreamChunk, iter_async_with_timeout
from services.security_utils import normalize_api_key, decode_base64_image, mask_secrets

logger = logging.getLogger(__name__)

_DEFAULT_GEMINI_TIMEOUT = float(os.getenv("AI_REQUEST_TIMEOUT_SECONDS", "45"))


class GeminiProvider(BaseAIProvider):
    def __init__(self, api_key: str = None):
        self.api_key = normalize_api_key(api_key or os.getenv("GEMINI_API_KEY"))
        if not self.api_key:
            raise ValueError("Gemini credentials missing or invalid format")

        try:
            from google import genai
            from google.genai import types

            timeout_ms = max(10000, int(_DEFAULT_GEMINI_TIMEOUT * 1000))
            http_opts = types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            )
            self.client = genai.Client(api_key=self.api_key, http_options=http_opts)
        except ImportError:
            raise ValueError("google-genai package is not installed")
        except Exception as exc:
            raise ValueError(f"Gemini client initialization failed: {mask_secrets(exc)}")

    @property
    def provider_name(self) -> str:
        return "gemini"

    def _convert_messages(self, messages: List[Dict[str, Any]]):
        """Extract system instructions separately and safely validate inline image parts."""
        from google.genai import types

        system_parts: List[str] = []
        gemini_messages: List[Dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "system":
                sys_text = msg.get("content", "")
                if sys_text:
                    system_parts.append(sys_text)
                continue
            elif role == "assistant":
                role = "model"
            else:
                role = "user"

            parts = []
            img_b64 = msg.get("image_base64")
            if img_b64:
                img_bytes, mime_type, err = decode_base64_image(img_b64)
                if img_bytes:
                    parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))
                    logger.info(f"[GeminiProvider] Attached inline image part ({len(img_bytes)} bytes, {mime_type})")
                else:
                    logger.warning(f"[GeminiProvider] Skipped invalid inline image: {err}")

            text_content = msg.get("content", "") or ""
            if text_content:
                parts.append(types.Part.from_text(text=text_content))
            elif not parts:
                parts.append(types.Part.from_text(text=""))

            gemini_messages.append({
                "role": role,
                "parts": parts,
            })

        system_instruction = "\n\n".join(system_parts).strip() if system_parts else None
        if not gemini_messages:
            gemini_messages.append({"role": "user", "parts": [types.Part.from_text(text="")]})
        return gemini_messages, system_instruction

    async def chat(self, messages: List[Dict[str, str]], model: str, **kwargs) -> AIResponse:
        from google.genai import types

        contents, system_instruction = self._convert_messages(messages)
        config = types.GenerateContentConfig(system_instruction=system_instruction) if system_instruction else None

        response = await asyncio.wait_for(
            self.client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            ),
            timeout=_DEFAULT_GEMINI_TIMEOUT,
        )

        text = ""
        try:
            text = (getattr(response, "text", None) or "").strip()
        except Exception:
            text = ""

        if not text:
            raise ValueError("Gemini returned empty response content")

        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0 if usage else 0
        completion_tokens = getattr(usage, "candidates_token_count", 0) or 0 if usage else 0
        total_tokens = getattr(usage, "total_token_count", 0) or 0 if usage else 0

        return AIResponse(
            content=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=model,
            provider=self.provider_name,
        )

    async def stream(self, messages: List[Dict[str, str]], model: str, **kwargs) -> AsyncGenerator[AIStreamChunk, None]:
        from google.genai import types

        contents, system_instruction = self._convert_messages(messages)
        config = types.GenerateContentConfig(system_instruction=system_instruction) if system_instruction else None

        response_stream = await asyncio.wait_for(
            self.client.aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
            ),
            timeout=_DEFAULT_GEMINI_TIMEOUT,
        )

        has_text = False
        async for chunk in iter_async_with_timeout(response_stream, _DEFAULT_GEMINI_TIMEOUT):
            usage = getattr(chunk, "usage_metadata", None)
            prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0 if usage else 0
            completion_tokens = getattr(usage, "candidates_token_count", 0) or 0 if usage else 0
            total_tokens = getattr(usage, "total_token_count", 0) or 0 if usage else 0

            chunk_text = ""
            try:
                chunk_text = getattr(chunk, "text", None) or ""
            except Exception:
                chunk_text = ""

            if chunk_text:
                has_text = True
            yield AIStreamChunk(
                content=chunk_text,
                is_done=False,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                model=model,
                provider=self.provider_name,
            )

        if not has_text:
            raise ValueError("Gemini returned empty response stream")

        yield AIStreamChunk(content="", is_done=True, model=model, provider=self.provider_name)

    async def embeddings(self, text: str, model: str, **kwargs) -> List[float]:
        raise NotImplementedError()

    async def image(self, prompt: str, model: str, **kwargs) -> str:
        raise NotImplementedError()
