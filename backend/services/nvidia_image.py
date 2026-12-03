"""
nvidia_image.py — NVIDIA FLUX text-to-image service for Grak AI.

Primary Model: black-forest-labs/flux-3-image-klein
Endpoint:      https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux-3-image-klein
Payload:       {"prompt": "...", "width": 1024, "height": 1024, "steps": 50}
               (strictly omits unsupported fields such as `seed` that cause HTTP 422 extra_forbidden)

Key priority:
  1. NVIDIA_API_KEY2 (primary key for flux-3-image-klein)
  2. NVIDIA_API_KEY  (fallback if NVIDIA_API_KEY2 is missing or fails)
  3. NVIDIA_IMAGE_MODEL (legacy fallback if neither key above is set)

Fallback chain on error / 4xx / 5xx / 429 / timeout / CONTENT_FILTERED:
  1. Secondary NVIDIA key (if NVIDIA_API_KEY differs from NVIDIA_API_KEY2)
  2. Pollinations (services.image_generation.generate_ai_image)
  A WARNING is always logged explaining why fallback occurred.

CONTENT_FILTERED handling:
  When NVIDIA returns finishReason == "CONTENT_FILTERED" (or empty base64 with
  that reason), the prompt is auto-sanitised via _sanitize_filtered_prompt()
  and retried once before falling back to Pollinations.

Provider:
  Every return dict includes "provider": "nvidia" | "pollinations" | "none",
  "model": <model_id>, and "fallback": bool so callers can log/debug cleanly.
"""

import os
import re
import uuid
import base64
import asyncio
import logging
import httpx
from typing import Dict, Any, List, Tuple

from services.image_generation import generate_ai_image as _pollinations
from services.security_utils import (
    MAX_IMAGE_PROMPT_CHARS,
    MAX_IMAGE_RAW_BYTES,
    clamp_image_dimensions,
    mask_secrets,
    normalize_api_key,
    sanitize_error_for_client,
)

logger = logging.getLogger(__name__)

# ── Paths ────────────────────────────────────────────────────────────────────
DOWNLOADS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "downloads")
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

# ── Model config ─────────────────────────────────────────────────────────────
NVIDIA_MODEL_ID = "black-forest-labs/flux-3-image-klein"
NVIDIA_INVOKE_URL = f"https://ai.api.nvidia.com/v1/genai/{NVIDIA_MODEL_ID}"
NVIDIA_TIMEOUT_SECONDS = 60.0


def _clean_env_key(var_name: str) -> str:
    return normalize_api_key(os.getenv(var_name, ""))


def _get_key_candidates() -> List[Tuple[str, str]]:
    """
    Returns ordered (env_var_name, key_value) candidates without ever logging values.
    Priority: NVIDIA_API_KEY2 -> NVIDIA_API_KEY -> NVIDIA_IMAGE_MODEL (legacy).
    """
    candidates: List[Tuple[str, str]] = []
    seen = set()

    for var_name in ("NVIDIA_API_KEY2", "NVIDIA_API_KEY", "NVIDIA_IMAGE_MODEL"):
        key = _clean_env_key(var_name)
        if key.startswith("nvapi-") and key not in seen:
            candidates.append((var_name, key))
            seen.add(key)

    return candidates


def _get_key() -> str:
    """Returns the primary NVIDIA API key (NVIDIA_API_KEY2 first, then NVIDIA_API_KEY). Never logs it."""
    candidates = _get_key_candidates()
    return candidates[0][1] if candidates else ""


# ── Prompt cleaning ───────────────────────────────────────────────────────────
_STRIP_PREFIXES = [
    "create image of ", "create image ", "generate image of ", "generate image ",
    "make image of ", "make an image of ", "make a image of ",
    "draw an image of ", "draw image of ", "draw a ", "draw an ",
    "generate a photo of ", "generate photo of ",
    "create a photo of ", "create photo of ",
    "photo of ", "image of ", "picture of ",
    "like a ", "like an ", "like ",
]

_QUALITY = ", detailed photo, soft natural lighting, high quality, 8k resolution, photorealistic"


def _clean_prompt(raw: str) -> str:
    """
    Strip chip/command prefixes, then expand short subjects with quality modifiers.
    The user's subject is ALWAYS preserved verbatim.
    """
    s = raw.strip()
    changed = True
    while changed:
        changed = False
        lower = s.lower()
        for prefix in _STRIP_PREFIXES:
            if lower.startswith(prefix):
                s = s[len(prefix):].strip()
                changed = True
                break

    if not s:
        s = raw.strip()

    words = s.split()
    if len(words) <= 5:
        article = "an" if s[0].lower() in "aeiou" else "a"
        return f"{article} {s}{_QUALITY}"
    if len(words) <= 25:
        return s + _QUALITY
    # Detailed / condensed prompts (>25 words) already specify style, lighting, and framing
    return s


# ── CONTENT_FILTERED sentinel & sanitizer ────────────────────────────────────

class _ContentFilteredError(Exception):
    """Raised when NVIDIA NIM returns finishReason == CONTENT_FILTERED."""


# Terms that commonly trip NVIDIA content filters; replaced with neutral equivalents.
_FILTER_SUBSTITUTIONS: List[Tuple[str, str]] = [
    (r"\bblood(?:y)?\b", "red liquid"),
    (r"\bviolenc[ey]\b", "action scene"),
    (r"\bviolent\b", "intense"),
    (r"\bgore\b", "scene"),
    (r"\bnude\b|\bnaked\b|\bunclothed\b", "figure"),
    (r"\bsex(?:ual)?\b|\berotic\b", "artistic"),
    (r"\bdead\b|\bcorpse\b|\bcadaver\b", "motionless figure"),
    (r"\bkill(?:ing)?\b|\bmurder\b|\bslaughter\b", "confrontation"),
    (r"\bweapon\b|\bgun\b|\bpistol\b|\brifle\b|\bsword\b|\bknife\b|\bdagger\b", "object"),
    (r"\bexplosion\b|\bbomb\b|\bblast\b", "burst of energy"),
    (r"\bterror(?:ist)?\b|\bjihadist\b", "figure"),
    (r"\bdrug[s]?\b|\bnarcotic[s]?\b", "substance"),
    (r"\bporn(?:ographic)?\b|\bxxx\b", "artistic"),
    (r"\bgraphic\b", "detailed"),
    (r"\bdark\s+and\s+disturbing\b", "moody"),
    (r"\bhorror\b", "suspenseful"),
    (r"\bsuicid[e|al]\b", "solitary figure"),
    (r"\bself-harm\b", "figure"),
]


def _sanitize_filtered_prompt(prompt: str) -> str:
    """
    Rewrite a CONTENT_FILTERED prompt into a neutral, safe visual description
    by substituting flagged terms with clean equivalents.
    Fast & deterministic — no LLM call required.
    """
    sanitized = prompt
    for pattern, replacement in _FILTER_SUBSTITUTIONS:
        sanitized = re.sub(pattern, replacement, sanitized, flags=re.IGNORECASE)
    # Append a safety hint so the model understands the intent
    if sanitized == prompt:
        # Nothing was substituted — fall back to a generic landscape scene
        sanitized = "a peaceful landscape scene, soft natural lighting, high quality"
    logger.info(f"[NVIDIA] Sanitised CONTENT_FILTERED prompt. original='{prompt[:80]}' sanitised='{sanitized[:80]}'")
    return sanitized


def _extract_nvidia_image(data: Dict[str, Any], prompt: str = "") -> Tuple[str | None, str | None]:
    """
    Parse known NVIDIA NIM image response formats.
    Returns (base64_str, direct_url).
    Raises _ContentFilteredError when finishReason == CONTENT_FILTERED.
    """
    b64 = None
    direct_url = None

    if "artifacts" in data and isinstance(data["artifacts"], list) and data["artifacts"]:
        art = data["artifacts"][0]

        # ── CONTENT_FILTERED detection ─────────────────────────────────────────
        finish_reason = art.get("finishReason", "")
        if finish_reason == "CONTENT_FILTERED":
            logger.warning(
                f"[NVIDIA] CONTENT_FILTERED model={NVIDIA_MODEL_ID} prompt='{prompt[:80]}'"
            )
            raise _ContentFilteredError(f"CONTENT_FILTERED: {prompt[:80]}")

        b64 = art.get("base64") or art.get("b64_json")
        if not b64:
            # Empty base64 may also accompany an unlabelled filter response
            if finish_reason and finish_reason != "SUCCESS":
                logger.warning(
                    f"[NVIDIA] Non-SUCCESS finishReason='{finish_reason}' with empty base64 "
                    f"model={NVIDIA_MODEL_ID} prompt='{prompt[:80]}'"
                )
            direct_url = art.get("url")
    elif "image" in data:
        val = data["image"]
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            direct_url = val
        else:
            b64 = val
    elif "b64_json" in data:
        b64 = data["b64_json"]
    elif "url" in data or "image_url" in data:
        direct_url = data.get("url") or data.get("image_url")
    elif "data" in data and isinstance(data["data"], list) and data["data"]:
        b64 = data["data"][0].get("b64_json")
        if not b64:
            direct_url = data["data"][0].get("url")

    return b64, direct_url


async def _call_nvidia_nim(
    api_key: str,
    key_source: str,
    enhanced_prompt: str,
    width: int,
    height: int,
) -> Tuple[str | None, str | None]:
    """
    Calls NVIDIA flux-3-image-klein with clean schema (no `seed` field).
    Auto-retries once with prompt-only payload if 422 extra_forbidden occurs.
    Returns (image_url, error_reason).
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    payload = {
        "prompt": enhanced_prompt,
        "width": width,
        "height": height,
        "steps": 50,
    }

    logger.info(
        f"[NVIDIA] Calling provider=nvidia model={NVIDIA_MODEL_ID} "
        f"key_source={key_source} prompt='{enhanced_prompt[:80]}'"
    )

    timeout_cfg = httpx.Timeout(connect=10.0, read=NVIDIA_TIMEOUT_SECONDS, write=15.0, pool=10.0)
    response = None

    try:
        async with httpx.AsyncClient(timeout=timeout_cfg) as client:
            for attempt in range(2):
                try:
                    response = await asyncio.wait_for(
                        client.post(NVIDIA_INVOKE_URL, headers=headers, json=payload),
                        timeout=NVIDIA_TIMEOUT_SECONDS + 5.0,
                    )
                except httpx.ConnectError as conn_err:
                    if attempt == 0:
                        logger.warning(f"[NVIDIA] Transient connect error ({key_source}), retrying once: {mask_secrets(conn_err)}")
                        await asyncio.sleep(0.5)
                        continue
                    raise

                if response.status_code in (502, 503, 504) and attempt == 0:
                    logger.warning(f"[NVIDIA] Transient HTTP {response.status_code} ({key_source}), retrying once.")
                    await asyncio.sleep(0.5)
                    continue
                break

            if response.status_code == 422:
                logger.warning(
                    f"[NVIDIA] HTTP 422 schema mismatch with full params ({mask_secrets(response.text[:200])}). "
                    f"Retrying {NVIDIA_MODEL_ID} with minimal prompt-only payload."
                )
                response = await asyncio.wait_for(
                    client.post(
                        NVIDIA_INVOKE_URL,
                        headers=headers,
                        json={"prompt": enhanced_prompt},
                    ),
                    timeout=NVIDIA_TIMEOUT_SECONDS + 5.0,
                )

        logger.info(
            f"[NVIDIA] HTTP status={response.status_code} model={NVIDIA_MODEL_ID} key_source={key_source}"
        )

        if response.status_code == 200:
            try:
                data = response.json()
            except Exception as json_err:
                logger.warning(f"[NVIDIA] Malformed JSON response ({key_source}): {mask_secrets(json_err)}")
                return None, "Malformed upstream JSON response"

            if not isinstance(data, dict):
                logger.warning(f"[NVIDIA] Non-dict JSON payload ({key_source}): {type(data).__name__}")
                return None, "Invalid upstream JSON structure"

            b64, direct_url = _extract_nvidia_image(data, enhanced_prompt)

            if b64:
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                try:
                    if len(b64) > MAX_IMAGE_RAW_BYTES * 2:
                        return None, "Decoded image exceeds size limit"
                    img_bytes = base64.b64decode(b64)
                    if not img_bytes or len(img_bytes) > MAX_IMAGE_RAW_BYTES * 2:
                        return None, "Invalid decoded image payload size"
                    fname = f"nvidia_{uuid.uuid4().hex[:12]}.png"
                    with open(os.path.join(DOWNLOADS_DIR, fname), "wb") as f:
                        f.write(img_bytes)
                    image_url = f"/api/images/{fname}"
                    logger.info(
                        f"[NVIDIA] SUCCESS provider=nvidia model={NVIDIA_MODEL_ID} "
                        f"key_source={key_source} file={fname} bytes={len(img_bytes)}"
                    )
                    return image_url, None
                except Exception as e:
                    err = f"base64 decode failed: {mask_secrets(e)}"
                    logger.error(f"[NVIDIA] {err}")
                    return None, "Image decode error"

            if direct_url and isinstance(direct_url, str) and direct_url.startswith("https://"):
                logger.info(
                    f"[NVIDIA] SUCCESS provider=nvidia model={NVIDIA_MODEL_ID} "
                    f"key_source={key_source} direct_url=true"
                )
                return direct_url, None

            err = f"Unrecognised response keys: {list(data.keys())}"
            logger.warning(f"[NVIDIA] {err} | body[:300]={mask_secrets(response.text[:300])}")
            return None, "Unrecognized response format"

        logger.warning(
            f"[NVIDIA] FAILED HTTP {response.status_code} ({key_source}) — body: {mask_secrets(response.text[:400])}"
        )
        return None, f"HTTP {response.status_code}"

    except (httpx.TimeoutException, asyncio.TimeoutError):
        err = f"Request timed out after {int(NVIDIA_TIMEOUT_SECONDS)}s ({key_source})"
        logger.error(f"[NVIDIA] {err}")
        return None, "timeout"
    except _ContentFilteredError:
        # Re-raise so the caller (generate_nvidia_image) can handle CONTENT_FILTERED
        # with auto-sanitize logic.  Do NOT swallow it here.
        raise
    except Exception as exc:
        logger.error(f"[NVIDIA] Exception ({key_source}): {mask_secrets(exc)}", exc_info=True)
        return None, "exception"


# ── Main function ─────────────────────────────────────────────────────────────
async def generate_nvidia_image(
    prompt: str,
    width: int = 1024,
    height: int = 1024,
    use_fallback_on_error: bool = True,
) -> Dict[str, Any]:
    """
    Primary: NVIDIA FLUX (black-forest-labs/flux-3-image-klein) using NVIDIA_API_KEY2
    (falling back to NVIDIA_API_KEY if NVIDIA_API_KEY2 is absent or fails).
    Automatic fallback: Pollinations on error / 4xx / 5xx / 429 / timeout.
    """
    raw = (prompt or "").strip()
    if not raw:
        return {"success": False, "error": "Empty prompt", "url": None, "provider": "none"}

    if len(raw) > MAX_IMAGE_PROMPT_CHARS:
        raw = raw[:MAX_IMAGE_PROMPT_CHARS].rsplit(" ", 1)[0]

    width, height = clamp_image_dimensions(width, height)
    enhanced = _clean_prompt(raw)
    key_candidates = _get_key_candidates()

    if not key_candidates:
        reason = "NVIDIA credentials missing or invalid format"
        logger.warning(f"[NVIDIA] {reason}")
        return await _fallback(raw, reason, width, height, use_fallback_on_error)

    last_error = "unknown error"
    for idx, (key_source, api_key) in enumerate(key_candidates):
        if idx > 0:
            logger.warning(
                f"[NVIDIA] ⚠ FALLBACK → Retrying {NVIDIA_MODEL_ID} with {key_source}. "
                f"Previous failure: {last_error}"
            )

        try:
            image_url, err = await _call_nvidia_nim(api_key, key_source, enhanced, width, height)
        except _ContentFilteredError:
            # ── Auto-sanitize and retry once with the same key ─────────────────
            sanitized = _sanitize_filtered_prompt(enhanced)
            logger.warning(
                f"[NVIDIA] CONTENT_FILTERED on key_source={key_source}. "
                f"Retrying once with sanitised prompt."
            )
            try:
                image_url, err = await _call_nvidia_nim(api_key, key_source, sanitized, width, height)
            except _ContentFilteredError:
                last_error = "CONTENT_FILTERED"
                logger.warning(
                    f"[NVIDIA] CONTENT_FILTERED persists after sanitisation "
                    f"({key_source}). Falling back."
                )
                continue

            if image_url:
                return {
                    "success": True,
                    "url": image_url,
                    "prompt": raw,
                    "enhanced_prompt": sanitized,
                    "provider": "nvidia",
                    "model": NVIDIA_MODEL_ID,
                    "fallback": idx > 0,
                }
            last_error = err or "unknown error"
            continue

        if image_url:
            return {
                "success": True,
                "url": image_url,
                "prompt": raw,
                "enhanced_prompt": enhanced,
                "provider": "nvidia",
                "model": NVIDIA_MODEL_ID,
                "fallback": idx > 0,
            }
        last_error = err or "unknown error"

    return await _fallback(raw, last_error, width, height, use_fallback_on_error)


async def _fallback(
    raw_prompt: str,
    reason: str,
    width: int,
    height: int,
    enabled: bool,
) -> Dict[str, Any]:
    """Logs a WARNING then calls Pollinations. Returns only sanitized error strings."""
    if not enabled:
        return {
            "success": False,
            "error": sanitize_error_for_client(reason, context="image"),
            "url": None,
            "provider": "none",
            "model": "none",
        }

    logger.warning(f"[NVIDIA] ⚠ FALLBACK → Pollinations. Reason: {reason}")
    try:
        result = await _pollinations(raw_prompt, width=width, height=height)
    except Exception as exc:
        logger.warning(f"[NVIDIA] Pollinations fallback exception: {mask_secrets(exc)}")
        result = {"success": False, "error": "unavailable"}

    if result.get("success"):
        logger.info(f"[NVIDIA] Fallback succeeded via Pollinations for prompt='{raw_prompt[:60]}'")
        return {
            "success": True,
            "url": result["url"],
            "prompt": raw_prompt,
            "enhanced_prompt": result.get("enhanced_prompt", raw_prompt),
            "provider": "pollinations",
            "model": result.get("model", "flux"),
            "fallback": True,
        }
    return {
        "success": False,
        "error": sanitize_error_for_client(result.get("error") or reason, context="image"),
        "url": None,
        "provider": "none",
        "model": "none",
        "fallback": True,
    }
