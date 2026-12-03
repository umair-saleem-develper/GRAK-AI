import os
import logging
from dotenv import load_dotenv
from services.security_utils import normalize_api_key, mask_secrets, sanitize_error_for_client

load_dotenv()
logger = logging.getLogger(__name__)


def _get_gemini_model():
    """Lazily and safely initialize legacy google.generativeai model without crashing import."""
    api_key = normalize_api_key(os.environ.get("GEMINI_API_KEY"))
    if not api_key:
        return None
    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        return genai.GenerativeModel("gemini-1.5-flash")
    except Exception as exc:
        logger.warning(f"[LegacyGemini] Initialization skipped: {mask_secrets(exc)}")
        return None


def generate_text(prompt: str) -> str:
    """Generates text using Google Gemini API with safe error handling."""
    model = _get_gemini_model()
    if not model:
        return sanitize_error_for_client("missing", context="chat")

    try:
        response = model.generate_content(prompt, request_options={"timeout": 30})
        text = getattr(response, "text", None) or ""
        return text or sanitize_error_for_client("empty", context="chat")
    except Exception as e:
        logger.warning(f"[LegacyGemini] API Error: {mask_secrets(e)}")
        return sanitize_error_for_client(e, context="chat")
