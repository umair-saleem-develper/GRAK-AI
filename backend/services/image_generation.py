import re
import asyncio
import urllib.parse
import httpx
import logging
from typing import Dict, Any

from services.security_utils import (
    clamp_image_dimensions,
    mask_secrets,
    sanitize_error_for_client,
)

logger = logging.getLogger(__name__)

_SAFE_MODEL_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


async def generate_ai_image(
    prompt: str,
    width: int = 1024,
    height: int = 768,
    model: str = "flux",
    is_diagram: bool = False,
) -> Dict[str, Any]:
    """
    Real AI Image Generation using Pollinations FLUX.1/SDXL engine.
    Performs bounded retries, strict timeout enforcement, promo/rate-limit rejection,
    and returns sanitized error messages.
    """
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"success": False, "error": "Empty prompt provided", "url": None}

    width, height = clamp_image_dimensions(width, height)
    safe_model = model.strip() if isinstance(model, str) and _SAFE_MODEL_SLUG_RE.match(model.strip()) else "flux"

    # Enhance prompt for clarity and detail
    words = clean_prompt.split()
    subject = clean_prompt
    changed = True
    while changed:
        changed = False
        lower = subject.lower()
        for prefix in (
            "like a ", "like an ", "like ", "generate image of ", "generate photo of ",
            "generate a ", "generate an ", "generate ", "create image of ", "create photo of ",
            "create a ", "create an ", "create ", "draw an image of ", "draw a ", "draw an ",
            "draw ", "make an image of ", "make a ", "make ", "picture of ", "image of ", "photo of ",
        ):
            if lower.startswith(prefix):
                subject = subject[len(prefix):].strip()
                changed = True
                break

    if is_diagram and "diagram" not in clean_prompt.lower():
        enhanced_prompt = f"schematic diagram of {subject}, labeled callouts, clean background, technical illustration"
    elif len(words) < 4:
        enhanced_prompt = f"a detailed photo of {subject}, professional lighting, high quality, 8k resolution"
    elif not is_diagram and len(words) < 7:
        enhanced_prompt = f"{clean_prompt}, highly detailed, 8k resolution, crisp lighting"
    else:
        enhanced_prompt = clean_prompt

    if len(enhanced_prompt) > 2200:
        enhanced_prompt = enhanced_prompt[:2200].rsplit(" ", 1)[0]

    encoded = urllib.parse.quote(enhanced_prompt)
    encoded_model = urllib.parse.quote(safe_model, safe="")
    image_url = (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width={width}&height={height}&model={encoded_model}&nologo=true&enhance=false"
    )

    timeout_cfg = httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0)

    try:
        async with httpx.AsyncClient(timeout=timeout_cfg, follow_redirects=True) as client:
            resp = None
            for attempt in range(2):
                try:
                    resp = await asyncio.wait_for(client.get(image_url), timeout=15.0)
                except httpx.ConnectError as conn_err:
                    if attempt == 0:
                        logger.warning(f"[ImageGeneration] Transient connect error, retrying once: {mask_secrets(conn_err)}")
                        await asyncio.sleep(0.5)
                        continue
                    raise

                if resp.status_code in (502, 503, 504) and attempt == 0:
                    logger.warning(f"[ImageGeneration] Transient HTTP {resp.status_code}, retrying once.")
                    await asyncio.sleep(0.5)
                    continue
                break

            content_type = resp.headers.get("content-type", "").lower().split(";")[0].strip()
            is_image_ct = content_type.startswith("image/")
            is_too_small = len(resp.content) < 3000

            if resp.status_code == 200 and is_image_ct and not is_too_small:
                logger.info(
                    f"[ImageGeneration] Successfully generated image "
                    f"({len(resp.content)} bytes, ct={content_type}) for: {clean_prompt[:50]}"
                )
                return {
                    "success": True,
                    "url": image_url,
                    "prompt": clean_prompt,
                    "enhanced_prompt": enhanced_prompt,
                    "width": width,
                    "height": height,
                    "model": safe_model,
                    "size_bytes": len(resp.content),
                }

            if resp.status_code == 200 and (not is_image_ct or is_too_small):
                logger.warning(
                    f"[ImageGeneration] Pollinations returned a promo/rate-limit response "
                    f"(size={len(resp.content)}, ct={content_type}). Treating as failure."
                )
                return {
                    "success": False,
                    "error": (
                        "Image generation is currently rate-limited by Pollinations. "
                        "Please try again in a moment."
                    ),
                    "url": None,
                }

            logger.warning(f"[ImageGeneration] Provider returned status {resp.status_code}")
            if resp.status_code == 429:
                return {
                    "success": False,
                    "error": "Image generation is currently rate-limited. Please try again in a moment.",
                    "url": None,
                }
            return {
                "success": False,
                "error": sanitize_error_for_client(f"HTTP {resp.status_code}", context="image"),
                "url": None,
            }
    except (httpx.TimeoutException, asyncio.TimeoutError):
        logger.error("[ImageGeneration] Generation timed out after 12s")
        return {
            "success": False,
            "error": "Image generation timed out. The model server might be busy, please retry.",
            "url": None,
        }
    except Exception as e:
        logger.error(f"[ImageGeneration] Exception during generation: {mask_secrets(e)}", exc_info=True)
        return {
            "success": False,
            "error": sanitize_error_for_client(e, context="image"),
            "url": None,
        }
