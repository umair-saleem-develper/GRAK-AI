import os
import logging
import requests
from dotenv import load_dotenv
from services.ai.identity import GRAK_IDENTITY_PROMPT
from services.security_utils import normalize_api_key, mask_secrets, sanitize_error_for_client

load_dotenv()
logger = logging.getLogger(__name__)

API_URL = "https://api.groq.com/openai/v1/chat/completions"


def generate_text(messages: list) -> str:
    """Generates text using Groq API with strict timeout and safe error isolation."""
    groq_key = normalize_api_key(os.environ.get("GROQ_API_KEY"))
    if not groq_key:
        return sanitize_error_for_client("missing", context="chat")

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }

    api_messages = [
        {
            "role": "system",
            "content": (
                f"{GRAK_IDENTITY_PROMPT}\n\nAlways provide highly detailed, step-by-step, "
                "and comprehensive answers. You must use Markdown formatting like headings (##), "
                "bullet points, code blocks, and bold text to make your answers professional and "
                "easy to read. Users may use Roman Urdu/Hindi or casual phrasing; infer intent intelligently."
            ),
        }
    ] + list(messages or [])

    payload = {
        "model": os.getenv("GROQ_MODEL", "llama-3.1-8b-instant"),
        "messages": api_messages,
        "temperature": 0.7,
        "max_tokens": 4000,
    }

    try:
        response = requests.post(API_URL, headers=headers, json=payload, timeout=(10, 30))
        if response.status_code == 200:
            data = response.json()
            choices = data.get("choices") or []
            if choices and choices[0].get("message", {}).get("content"):
                return choices[0]["message"]["content"].strip()
            logger.warning("[LegacyGroq] Empty choices returned from Groq.")
            return sanitize_error_for_client("empty", context="chat")
        logger.warning(f"[LegacyGroq] HTTP {response.status_code}")
        return sanitize_error_for_client(f"HTTP {response.status_code}", context="chat")
    except requests.exceptions.Timeout:
        logger.warning("[LegacyGroq] Request timed out.")
        return sanitize_error_for_client("timeout", context="chat")
    except Exception as e:
        logger.warning(f"[LegacyGroq] Request Error: {mask_secrets(e)}")
        return sanitize_error_for_client(e, context="chat")
