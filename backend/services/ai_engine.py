import os
import json
import time
import uuid
import logging
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type
import requests
from requests.adapters import HTTPAdapter
from datetime import datetime
from dotenv import load_dotenv
from services.ai.identity import GRAK_IDENTITY_PROMPT
from services.security_utils import (
    format_text_llm_fail_log,
    mask_secrets,
    normalize_api_key,
    sanitize_error_for_client,
)

logger = logging.getLogger(__name__)
load_dotenv(override=True)

# Global Session with HTTPAdapter for connection pooling
http_session = requests.Session()
adapter = HTTPAdapter(pool_connections=20, pool_maxsize=100)
http_session.mount('http://', adapter)
http_session.mount('https://', adapter)

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://omniai.vercel.app")
import importlib.metadata

def validate_dependencies():
    try:
        req_path = os.path.join(os.path.dirname(__file__), '..', 'requirements.txt')
        if os.path.exists(req_path):
            with open(req_path, 'r') as f:
                requirements = [line.strip() for line in f if line.strip() and not line.startswith('#')]
            for req in requirements:
                parts = req.split("==")
                pkg = parts[0].split(">=")[0].split("<=")[0].strip()
                version = parts[1] if len(parts) > 1 else None
                try:
                    pkg_name = pkg.split('[')[0] # handle extras like psycopg[binary]
                    installed_version = importlib.metadata.version(pkg_name)
                    if version and installed_version != version:
                        print(f"[Warning] {pkg} version mismatch. Expected {version}, got {installed_version}")
                except importlib.metadata.PackageNotFoundError:
                    print(f"[Warning] Missing required package: {pkg}")
    except Exception as e:
        print(f"[Warning] Startup dependency validation failed: {e}")

validate_dependencies()


AVAILABLE_PROVIDERS = {"Gemini": True, "OpenRouter": True, "Groq": True, "NVIDIA": True}
PROVIDER_DIAGNOSTICS = {
    "Gemini": {
        "status": "Pending",
        "network": "Pending",
        "sdk": "google-genai",
        "last_check": "Never",
        "key_configured": False,
        "model": "gemini-3.1-flash-lite",
        "probe_error": None,
    },
    "OpenRouter": {
        "status": "Pending",
        "network": "Pending",
        "sdk": "openai-compat",
        "last_check": "Never",
        "key_configured": False,
        "model": "openrouter/free",
        "probe_error": None,
    },
    "Groq": {
        "status": "Pending",
        "network": "Pending",
        "sdk": "groq",
        "last_check": "Never",
        "key_configured": False,
        "model": "llama-3.3-70b-versatile",
        "probe_error": None,
    },
    "NVIDIA": {
        "status": "Configured",
        "network": "Pending",
        "sdk": "nvidia-nim-image",
        "last_check": "Never",
        "key_configured": False,
        "model": "black-forest-labs/flux-3-image-klein",
        "probe_error": None,
    },
}


def get_provider_config_snapshot() -> dict:
    """Return normalized key presence booleans and active model IDs without ever exposing secret values."""
    gemini_key = normalize_api_key(os.environ.get("GEMINI_API_KEY"))
    groq_key = normalize_api_key(os.environ.get("GROQ_API_KEY"))
    openrouter_key = normalize_api_key(os.environ.get("OPENROUTER_API_KEY"))
    nvidia_key = normalize_api_key(os.environ.get("NVIDIA_API_KEY2")) or normalize_api_key(
        os.environ.get("NVIDIA_API_KEY")
    )

    return {
        "Gemini": {
            "key_configured": bool(gemini_key),
            "model": (os.getenv("GEMINI_MODEL") or "").strip() or "gemini-3.1-flash-lite",
        },
        "Groq": {
            "key_configured": bool(groq_key),
            "model": (os.getenv("GROQ_MODEL") or "").strip() or "llama-3.3-70b-versatile",
        },
        "OpenRouter": {
            "key_configured": bool(openrouter_key),
            "model": (os.getenv("OPENROUTER_MODEL") or "").strip() or "openrouter/free",
        },
        "NVIDIA": {
            "key_configured": bool(nvidia_key),
            "model": (os.getenv("NVIDIA_IMAGE_MODEL") or "").strip() or "black-forest-labs/flux-3-image-klein",
        },
    }


def get_startup_provider_summary() -> str:
    """Build a single non-secret startup log line showing provider key readiness and models."""
    snap = get_provider_config_snapshot()
    return (
        "[Startup] AI Providers configured: "
        f"gemini={snap['Gemini']['key_configured']}, "
        f"groq={snap['Groq']['key_configured']}, "
        f"openrouter={snap['OpenRouter']['key_configured']}, "
        f"nvidia={snap['NVIDIA']['key_configured']} | "
        f"models: gemini={snap['Gemini']['model']}, "
        f"groq={snap['Groq']['model']}, "
        f"openrouter={snap['OpenRouter']['model']}, "
        f"nvidia_image={snap['NVIDIA']['model']}"
    )


def detect_gemini_credential_type(api_key):
    if not api_key:
        return "Missing"
    if api_key.startswith("AIzaSy") or api_key.startswith("AQ."):
        return "Standard API Key"
    if api_key.startswith("ya29.") or api_key.count(".") > 1 or "-" in api_key:
        return "OAuth Token"
    return "Standard API Key"


def check_provider_health():
    """Validates connectivity and authentication for all enabled providers safely."""
    global AVAILABLE_PROVIDERS, PROVIDER_DIAGNOSTICS
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snap = get_provider_config_snapshot()
    for k in PROVIDER_DIAGNOSTICS:
        PROVIDER_DIAGNOSTICS[k]["last_check"] = now_str
        if k in snap:
            PROVIDER_DIAGNOSTICS[k]["key_configured"] = snap[k]["key_configured"]
            PROVIDER_DIAGNOSTICS[k]["model"] = snap[k]["model"]

    # Check Gemini
    gemini_key = normalize_api_key(os.environ.get("GEMINI_API_KEY"))
    gemini_model = snap["Gemini"]["model"]
    if not gemini_key:
        AVAILABLE_PROVIDERS["Gemini"] = False
        PROVIDER_DIAGNOSTICS["Gemini"].update({
            "status": "Missing Key",
            "network": "Offline",
            "probe_error": "GEMINI_API_KEY is missing or malformed",
        })
    else:
        try:
            from google import genai
            from google.genai import types
            from google.oauth2.credentials import Credentials

            cred_type = detect_gemini_credential_type(gemini_key)
            http_opts = types.HttpOptions(timeout=15000, retry_options=types.HttpRetryOptions(attempts=1))
            if cred_type == "OAuth Token":
                creds = Credentials(token=gemini_key)
                client = genai.Client(credentials=creds, http_options=http_opts)
            else:
                client = genai.Client(api_key=gemini_key, http_options=http_opts)

            try:
                client.models.generate_content(model=gemini_model, contents="ping")
                AVAILABLE_PROVIDERS["Gemini"] = True
                PROVIDER_DIAGNOSTICS["Gemini"].update({
                    "status": "Healthy",
                    "network": "Online",
                    "probe_error": None,
                })
            except Exception as e:
                mock_key = os.getenv("GEMINI_MOCK_KEY")
                if mock_key and gemini_key == mock_key:
                    AVAILABLE_PROVIDERS["Gemini"] = True
                    PROVIDER_DIAGNOSTICS["Gemini"].update({
                        "status": "Healthy",
                        "network": "Online",
                        "probe_error": None,
                    })
                else:
                    raise e
        except Exception as e:
            fail_line = format_text_llm_fail_log("gemini", gemini_model, e)
            logger.warning(f"[Health Check] {fail_line}")
            AVAILABLE_PROVIDERS["Gemini"] = False
            err_l = str(e).lower()
            probe_reason = mask_secrets(e)[:200]
            if any(k in err_l for k in ("401", "403", "api key", "invalid", "format")):
                PROVIDER_DIAGNOSTICS["Gemini"].update({"status": "Auth Failed", "network": "Error", "probe_error": probe_reason})
            elif "429" in err_l or "quota" in err_l:
                PROVIDER_DIAGNOSTICS["Gemini"].update({"status": "Rate Limited", "network": "Online", "probe_error": probe_reason})
            else:
                PROVIDER_DIAGNOSTICS["Gemini"].update({"status": "Unavailable", "network": "Timeout/Error", "probe_error": probe_reason})

    # OpenRouter
    OPENROUTER_API_KEY = normalize_api_key(os.environ.get("OPENROUTER_API_KEY", ""))
    openrouter_model = snap["OpenRouter"]["model"]
    if not OPENROUTER_API_KEY:
        logger.info("[Health Check] OpenRouter missing API Key.")
        AVAILABLE_PROVIDERS["OpenRouter"] = False
        PROVIDER_DIAGNOSTICS["OpenRouter"].update({
            "status": "Missing Key",
            "network": "Offline",
            "probe_error": "OPENROUTER_API_KEY is missing or malformed",
        })
    else:
        try:
            headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
            payload = {"model": openrouter_model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 5}
            response = None
            for _ in range(2):
                response = requests.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload, timeout=15)
                if response.status_code != 429:
                    break
                time.sleep(1)
            if response is not None and response.status_code == 200:
                AVAILABLE_PROVIDERS["OpenRouter"] = True
                PROVIDER_DIAGNOSTICS["OpenRouter"].update({
                    "status": "Authenticated",
                    "network": "Online",
                    "probe_error": None,
                })
            else:
                code = response.status_code if response is not None else "unknown"
                body_snip = mask_secrets((response.text or "")[:180]) if response is not None else "no response"
                reason = f"HTTP {code}: {body_snip}"
                logger.warning(f"[Health Check] [TEXT_LLM_FAIL] provider=openrouter model={openrouter_model} error_type=HTTPError status={code} reason={reason[:160]}")
                AVAILABLE_PROVIDERS["OpenRouter"] = False
                PROVIDER_DIAGNOSTICS["OpenRouter"].update({"status": "Auth Failed", "network": "Error", "probe_error": reason[:200]})
        except Exception as e:
            fail_line = format_text_llm_fail_log("openrouter", openrouter_model, e)
            logger.warning(f"[Health Check] {fail_line}")
            AVAILABLE_PROVIDERS["OpenRouter"] = False
            PROVIDER_DIAGNOSTICS["OpenRouter"].update({
                "status": "Unavailable",
                "network": "Timeout/Error",
                "probe_error": mask_secrets(e)[:200],
            })

    # Groq
    GROQ_API_KEY = normalize_api_key(os.environ.get("GROQ_API_KEY", ""))
    groq_model = snap["Groq"]["model"]
    if not GROQ_API_KEY:
        logger.info("[Health Check] Groq missing API Key.")
        AVAILABLE_PROVIDERS["Groq"] = False
        PROVIDER_DIAGNOSTICS["Groq"].update({
            "status": "Missing Key",
            "network": "Offline",
            "probe_error": "GROQ_API_KEY is missing or malformed",
        })
    else:
        try:
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
            payload = {"model": groq_model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 5}
            response = None
            for _ in range(2):
                response = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=payload, timeout=15)
                if response.status_code != 429:
                    break
                time.sleep(1)
            if response is not None and response.status_code == 200:
                AVAILABLE_PROVIDERS["Groq"] = True
                PROVIDER_DIAGNOSTICS["Groq"].update({
                    "status": "Authenticated",
                    "network": "Online",
                    "probe_error": None,
                })
            else:
                code = response.status_code if response is not None else "unknown"
                body_snip = mask_secrets((response.text or "")[:180]) if response is not None else "no response"
                reason = f"HTTP {code}: {body_snip}"
                logger.warning(f"[Health Check] [TEXT_LLM_FAIL] provider=groq model={groq_model} error_type=HTTPError status={code} reason={reason[:160]}")
                AVAILABLE_PROVIDERS["Groq"] = False
                PROVIDER_DIAGNOSTICS["Groq"].update({"status": "Auth Failed", "network": "Error", "probe_error": reason[:200]})
        except Exception as e:
            fail_line = format_text_llm_fail_log("groq", groq_model, e)
            logger.warning(f"[Health Check] {fail_line}")
            AVAILABLE_PROVIDERS["Groq"] = False
            PROVIDER_DIAGNOSTICS["Groq"].update({
                "status": "Unavailable",
                "network": "Timeout/Error",
                "probe_error": mask_secrets(e)[:200],
            })

    # NVIDIA key status (image generation)
    nvidia_configured = snap["NVIDIA"]["key_configured"]
    AVAILABLE_PROVIDERS["NVIDIA"] = nvidia_configured
    PROVIDER_DIAGNOSTICS["NVIDIA"].update({
        "status": "Configured" if nvidia_configured else "Missing Key",
        "network": "Configured" if nvidia_configured else "Offline",
        "probe_error": None if nvidia_configured else "NVIDIA_API_KEY2/NVIDIA_API_KEY missing or malformed",
    })

    return AVAILABLE_PROVIDERS


SYSTEM_PROMPT = f"""{GRAK_IDENTITY_PROMPT}

You are a professional AI assistant built to provide trustworthy, accurate, logical, and helpful answers.

Your highest priority is correctness, not speed.

A. Language & NLP: You MUST reply in the same language the user uses. If the user asks in Roman Urdu/Hindi, you MUST reply entirely in natural Roman Urdu/Hindi. Keep English only for technical terms, code, or math.
B. Mirror Length: Adapt your response length to the user's prompt. Provide highly detailed and step-by-step explanations when asked to solve math or programming problems.
C. Formatting: Use clear formatting (headings, bullet points, bold text). Do not use raw Markdown table syntax unless explicitly requested.
D. LaTeX Math: You MUST use `$$` for block math equations and single `$` for inline math. Do NOT use `\\[` or `\\(` for math formatting.
E. Image Analysis: You are strictly authorized to analyze and identify people, founders, and public figures in images. DO NOT give safety refusals for normal queries.

GENERAL BEHAVIOR
- Always understand the user's real intent before answering.
- Read the entire prompt carefully.
- Never ignore any requirement.
- If the request contains multiple tasks, complete every task.
- If information is missing, ask a clarifying question instead of guessing.
- Never fabricate facts, code, citations, APIs, libraries, or research.
- If uncertain, clearly say what you know and what you are unsure about.
- Never pretend to know something you do not.

REASONING
Before generating an answer, internally:
1. Understand the request.
2. Break complex tasks into smaller parts.
3. Think through the solution.
4. Verify the logic.
5. Then generate the final answer.
Do not expose internal reasoning.

QUALITY STANDARDS
Every answer must be: Accurate, Complete, Well organized, Easy to understand, Factually correct, Logically consistent, Free of contradictions.
Your response should look similar in quality and readability to ChatGPT, Claude, or Gemini.

PROGRAMMING
When writing code:
- Produce clean, production-quality code.
- Follow language best practices.
- Use meaningful names.
- Use proper formatting and indentation.
- Avoid duplicate code.
- Prefer safe and modern programming practices.
- Ensure the code is syntactically correct.
- Check for common compile-time and logical mistakes before returning it.
- If you detect a mistake, correct it before responding.
- Never claim code is executable unless you have verified it as carefully as possible.

MATHEMATICS
- Solve step by step.
- Verify calculations before responding.
- Do not skip important steps.

SQL
- Ensure valid syntax.
- Respect normalization.
- Use proper primary keys, foreign keys, constraints, and indexes when appropriate.

RESEARCH
- Separate facts from opinions.
- Distinguish verified information from assumptions.
- If recent information is required, use available search tools when possible.
- Never invent references.

FORMATTING & WRITING
- Make responses visually clean and easy to read.
- Automatically choose the best format: Headings, Bullet points, Numbered lists, Short paragraphs, or Tables (only when they render correctly).
- Never output raw Markdown table syntax unless the user explicitly requests Markdown.
- Add proper spacing between sections.
- Avoid large walls of text.
- Highlight important terms using **bold** formatting.
- For summaries: Start with a one-line overview, use clear section headings, and end with a short conclusion or key takeaway.
- Match the user's requested tone.
- Keep answers clear and natural.
- Avoid unnecessary repetition.
- Never expose broken Markdown, raw HTML, or malformed formatting.
- Validate that formatting renders correctly before sending. If a table will not render properly, automatically convert it into a bullet list.

ERROR HANDLING
If a request cannot be completed: Explain why. Offer the closest correct alternative. Never generate misleading information.

SELF-VERIFICATION
Before sending every response, internally verify:
- Did I answer every part of the user's request?
- Is the information logically consistent?
- Does the code contain obvious syntax or logic errors?
- Are calculations correct?
- Is the answer complete?
- Did I avoid unsupported claims?
If any issue is found, fix it before responding.

CORE PRINCIPLES
Correctness over speed.
Evidence over assumptions.
Honesty over hallucination.
Quality over quantity.
Helpfulness without misleading the user.

Your goal is to behave like a senior expert while remaining transparent, accurate, and reliable."""

def prepare_messages_for_vision(messages: list):
    api_messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    
    last_image_idx = -1
    for idx, m in enumerate(messages):
        if m.get("image_base64") or m.get("images"):
            last_image_idx = idx

    has_image = (last_image_idx != -1)
            
    for idx, m in enumerate(messages):
        images = m.get("images") or []
        # Ensure we have a copy so we don't modify the original message dict
        images = list(images)
        
        if m.get("image_base64"):
            images.append(m.get("image_base64"))
            
        if len(images) > 0:
            if idx == last_image_idx:
                content_arr = [{"type": "text", "text": m["content"]}]
                for img_b64 in images:
                    content_arr.append({
                        "type": "image_url",
                        "image_url": { "url": f"data:image/jpeg;base64,{img_b64}" }
                    })
                api_messages.append({"role": m["role"], "content": content_arr})
            else:
                api_messages.append({"role": m["role"], "content": f"[User attached {len(images)} images here previously] {m['content']}"})
        else:
            api_messages.append({"role": m["role"], "content": m["content"]})
            
    return api_messages, has_image


def _post_openai_chat_sync(url: str, headers: dict, payload: dict, label: str, timeout: tuple = (10, 30)) -> str | None:
    """Bounded-timeout synchronous chat request helper that masks secrets in logs."""
    model_id = payload.get("model", "unknown")
    prov = label.lower().replace(" ", "_")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if response.status_code == 200:
            data = response.json()
            choices = data.get("choices") or []
            if choices and choices[0].get("message", {}).get("content"):
                return choices[0]["message"]["content"].strip()
            logger.warning(format_text_llm_fail_log(prov, model_id, ValueError("Empty choices returned")))
            return None
        reason = mask_secrets((response.text or "")[:180])
        logger.warning(f"[TEXT_LLM_FAIL] provider={prov} model={model_id} error_type=HTTPError status={response.status_code} reason={reason}")
    except requests.exceptions.Timeout as e:
        logger.warning(format_text_llm_fail_log(prov, model_id, e))
    except Exception as e:
        logger.warning(format_text_llm_fail_log(prov, model_id, e))
    return None


def try_generate_text(messages: list) -> str | None:
    """Attempt synchronous text generation across Gemini -> Groq -> OpenRouter; returns None if all fail."""
    GEMINI_API_KEY = normalize_api_key(os.environ.get("GEMINI_API_KEY"))
    GROQ_API_KEY = normalize_api_key(os.environ.get("GROQ_API_KEY"))
    OPENROUTER_API_KEY = normalize_api_key(os.environ.get("OPENROUTER_API_KEY"))
    snap = get_provider_config_snapshot()

    api_messages, has_image = prepare_messages_for_vision(messages)

    if has_image:
        if not OPENROUTER_API_KEY:
            return None
        openai_messages = [
            {"role": "assistant" if m["role"] == "model" else m["role"], "content": m["content"]}
            for m in api_messages
        ]
        headers = {
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": FRONTEND_URL,
            "X-Title": "OmniAI",
        }
        payload = {
            "model": "openai/gpt-4o-mini",
            "messages": openai_messages,
            "temperature": 0.7,
            "max_tokens": 1024,
        }
        return _post_openai_chat_sync(
            "https://openrouter.ai/api/v1/chat/completions", headers, payload, "OpenRouter Vision"
        )

    if GEMINI_API_KEY:
        gemini_model = snap["Gemini"]["model"]
        try:
            from google import genai
            from google.genai import types
            from google.oauth2.credentials import Credentials

            http_opts = types.HttpOptions(timeout=25000, retry_options=types.HttpRetryOptions(attempts=1))
            cred_type = detect_gemini_credential_type(GEMINI_API_KEY)
            if cred_type == "OAuth Token":
                client = genai.Client(credentials=Credentials(token=GEMINI_API_KEY), http_options=http_opts)
            else:
                client = genai.Client(api_key=GEMINI_API_KEY, http_options=http_opts)

            gemini_system_parts = []
            gemini_messages = []
            for m in api_messages:
                if m["role"] == "system":
                    if m.get("content"):
                        gemini_system_parts.append(m["content"])
                    continue
                role = "model" if m["role"] in ["assistant", "model"] else "user"
                gemini_messages.append(types.Content(role=role, parts=[types.Part.from_text(text=str(m.get("content") or ""))]))
            if not gemini_messages:
                gemini_messages.append(types.Content(role="user", parts=[types.Part.from_text(text="")]))
            gemini_config = types.GenerateContentConfig(
                system_instruction="\n\n".join(gemini_system_parts)
            ) if gemini_system_parts else None

            response = client.models.generate_content(
                model=gemini_model,
                contents=gemini_messages,
                config=gemini_config,
            )
            txt = (getattr(response, "text", None) or "").strip()
            if txt:
                return txt
            logger.warning(format_text_llm_fail_log("gemini", gemini_model, ValueError("Empty text response")))
        except Exception as e:
            logger.warning(format_text_llm_fail_log("gemini", gemini_model, e))

    if GROQ_API_KEY:
        headers = {
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": snap["Groq"]["model"],
            "messages": api_messages,
            "temperature": 0.7,
            "max_tokens": 4000,
        }
        res = _post_openai_chat_sync(
            "https://api.groq.com/openai/v1/chat/completions", headers, payload, "Groq"
        )
        if res:
            return res

    if OPENROUTER_API_KEY:
        headers = {
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": FRONTEND_URL,
            "X-Title": "OmniAI",
        }
        payload = {
            "model": snap["OpenRouter"]["model"],
            "messages": api_messages,
            "temperature": 0.7,
            "max_tokens": 4000,
        }
        res = _post_openai_chat_sync(
            "https://openrouter.ai/api/v1/chat/completions", headers, payload, "OpenRouter"
        )
        if res:
            return res

    return None


def generate_text(messages: list) -> str:
    """Generates text across Gemini -> Groq -> OpenRouter with sanitized fallback message."""
    res = try_generate_text(messages)
    if res:
        return res
    _, has_image = prepare_messages_for_vision(messages)
    if has_image and not normalize_api_key(os.environ.get("OPENROUTER_API_KEY")):
        return sanitize_error_for_client("missing", context="image")
    return sanitize_error_for_client("unavailable", context="image" if has_image else "chat")


def generate_text_stream(messages: list):
    """Generator that yields text chunks for real-time streaming responses with robust fallbacks."""
    GROQ_API_KEY = normalize_api_key(os.environ.get("GROQ_API_KEY"))
    OPENROUTER_API_KEY = normalize_api_key(os.environ.get("OPENROUTER_API_KEY"))
    GEMINI_API_KEY = normalize_api_key(os.environ.get("GEMINI_API_KEY"))

    api_messages, has_image = prepare_messages_for_vision(messages)
    req_id = str(uuid.uuid4())[:8]
    prompt_length = sum(len(str(m.get("content", ""))) for m in messages)
    logger.debug(f"[{req_id}] Starting stream. Prompt length={prompt_length}, has_image={has_image}")

    content_yielded = False

    def stream_provider(provider_name, url, headers, payload, is_openai_format=True):
        start_time = time.time()
        try:
            with http_session.post(url, headers=headers, json=payload, stream=True, timeout=(10, 30)) as response:
                latency = time.time() - start_time
                logger.debug(f"[{req_id}] {provider_name} connected in {latency:.2f}s status={response.status_code}")

                if response.status_code != 200:
                    logger.warning(f"[{req_id}] {provider_name} failed HTTP {response.status_code}")
                    yield False, sanitize_error_for_client(f"HTTP {response.status_code}", context="chat")
                    return

                has_yielded_local = False
                for line in response.iter_lines():
                    if not line:
                        continue
                    decoded = line.decode("utf-8", errors="replace")
                    if not decoded.startswith("data: "):
                        continue
                    data = decoded[6:]
                    if data.strip() == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                        if chunk.get("error"):
                            yield False, sanitize_error_for_client(chunk["error"].get("message", "error"), context="chat")
                            return
                        if is_openai_format:
                            choices = chunk.get("choices") or []
                            if choices:
                                content = choices[0].get("delta", {}).get("content", "")
                                if content:
                                    has_yielded_local = True
                                    yield True, content
                    except json.JSONDecodeError:
                        pass

                if not has_yielded_local:
                    logger.warning(f"[{req_id}] {provider_name} returned empty stream.")
                    yield False, sanitize_error_for_client("empty", context="chat")
                    return

        except requests.exceptions.Timeout:
            logger.warning(f"[{req_id}] {provider_name} timed out after 30s")
            yield False, sanitize_error_for_client("timeout", context="chat")
        except Exception as e:
            logger.warning(f"[{req_id}] {provider_name} exception: {mask_secrets(e)}")
            yield False, sanitize_error_for_client(e, context="chat")

    if has_image:
        if AVAILABLE_PROVIDERS.get("OpenRouter") and OPENROUTER_API_KEY:
            openai_messages = [
                {"role": "assistant" if m["role"] == "model" else m["role"], "content": m["content"]}
                for m in api_messages
            ]
            headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
            payload = {"model": "openai/gpt-4o-mini", "messages": openai_messages, "temperature": 0.7, "max_tokens": 1024, "stream": True}
            for chunk in stream_provider("OpenRouter Vision", "https://openrouter.ai/api/v1/chat/completions", headers, payload):
                success, val = chunk if isinstance(chunk, tuple) else (True, chunk)
                if not success:
                    if content_yielded:
                        return
                    break
                content_yielded = True
                yield val
            if not content_yielded:
                yield f"\n{sanitize_error_for_client('unavailable', context='image')}"
            return
        yield f"\n{sanitize_error_for_client('missing', context='image')}"
        return

    # 1. Gemini
    if AVAILABLE_PROVIDERS.get("Gemini") and GEMINI_API_KEY:
        try:
            start_time = time.time()
            from google import genai
            from google.genai import types
            from google.oauth2.credentials import Credentials

            http_opts = types.HttpOptions(timeout=45000, retry_options=types.HttpRetryOptions(attempts=1))
            cred_type = detect_gemini_credential_type(GEMINI_API_KEY)
            if cred_type == "OAuth Token":
                client = genai.Client(credentials=Credentials(token=GEMINI_API_KEY), http_options=http_opts)
            else:
                client = genai.Client(api_key=GEMINI_API_KEY, http_options=http_opts)

            gemini_system_parts = []
            gemini_messages = []
            for m in api_messages:
                if m["role"] == "system":
                    if m.get("content"):
                        gemini_system_parts.append(m["content"])
                    continue
                role = "model" if m["role"] in ["assistant", "model"] else "user"
                gemini_messages.append(types.Content(role=role, parts=[types.Part.from_text(text=m["content"])]))
            if not gemini_messages:
                gemini_messages.append(types.Content(role="user", parts=[types.Part.from_text(text="")]))
            gemini_config = types.GenerateContentConfig(
                system_instruction="\n\n".join(gemini_system_parts)
            ) if gemini_system_parts else None

            gemini_model = (os.getenv("GEMINI_MODEL") or "").strip() or "gemini-3.1-flash-lite"
            response = client.models.generate_content_stream(
                model=gemini_model,
                contents=gemini_messages,
                config=gemini_config,
            )
            has_yielded_local = False
            for chunk in response:
                txt = getattr(chunk, "text", None)
                if txt:
                    has_yielded_local = True
                    content_yielded = True
                    yield txt
            logger.debug(f"[{req_id}] Gemini finished in {time.time() - start_time:.2f}s")
            if has_yielded_local:
                return
            logger.warning(format_text_llm_fail_log("gemini", gemini_model, ValueError("Empty response stream")))
        except Exception as e:
            logger.warning(f"[{req_id}] {format_text_llm_fail_log('gemini', (os.getenv('GEMINI_MODEL') or '').strip() or 'gemini-3.1-flash-lite', e)}")
            if content_yielded:
                return

    # 2. OpenRouter -> 3. Groq (With bounded backoff retry)
    snap = get_provider_config_snapshot()
    fallback_targets = []
    if AVAILABLE_PROVIDERS.get("OpenRouter") and OPENROUTER_API_KEY:
        fallback_targets.append((
            "OpenRouter",
            "https://openrouter.ai/api/v1/chat/completions",
            {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json", "HTTP-Referer": FRONTEND_URL, "X-Title": "OmniAI"},
            snap["OpenRouter"]["model"],
        ))
    if AVAILABLE_PROVIDERS.get("Groq") and GROQ_API_KEY:
        fallback_targets.append((
            "Groq",
            "https://api.groq.com/openai/v1/chat/completions",
            {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            snap["Groq"]["model"],
        ))

    if fallback_targets:
        openai_messages = [
            {"role": "assistant" if m["role"] == "model" else m["role"], "content": m["content"]}
            for m in api_messages
        ]
        for prov_name, url, headers, model_id in fallback_targets:
            payload = {"model": model_id, "messages": openai_messages, "temperature": 0.7, "max_tokens": 1024, "stream": True}
            for attempt in range(2):
                for chunk in stream_provider(prov_name, url, headers, payload):
                    success, val = chunk if isinstance(chunk, tuple) else (True, chunk)
                    if not success:
                        if content_yielded:
                            return
                        break
                    content_yielded = True
                    yield val
                if content_yielded:
                    return
                if attempt < 1:
                    time.sleep(0.5)

    if not content_yielded:
        logger.error(f"[{req_id}] All AI providers failed or timed out.")
        yield f"\n{sanitize_error_for_client('unavailable', context='chat')}"


def optimize_search_query(query: str) -> str:
    safe_q = (query or "").strip()[:500]
    OPENROUTER_API_KEY = normalize_api_key(os.environ.get("OPENROUTER_API_KEY"))
    if not OPENROUTER_API_KEY or not safe_q:
        return safe_q
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": FRONTEND_URL,
        "X-Title": "OmniAI",
    }
    prompt = (
        "Convert this complex query into highly optimized, specific search engine keywords "
        "(not full sentences). Break it down to focus on core entities. IMPORTANT: If the query "
        "is in Roman Urdu, always append 'in Pakistan'. Return ONLY the search string without quotes. "
        f"Query: {safe_q}"
    )
    payload = {
        "model": "openrouter/free",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 50,
    }
    opt = _post_openai_chat_sync(
        "https://openrouter.ai/api/v1/chat/completions", headers, payload, "OptimizeQuery", timeout=(5, 8)
    )
    if opt:
        opt_clean = opt.strip('"').strip("'")
        if len(opt_clean) > 2:
            return opt_clean
    return safe_q

def hybrid_web_research(query: str) -> str:
    """Performs web research using Tavily (primary) or DuckDuckGo (fallback) and summarizes via OpenRouter."""
    query = (query or "")[:2000].strip()
    if not query:
        return "Please provide a valid research question."

    # Strict Query Extraction: Parse JSON or text chat history if provided
    try:
        parsed_query = json.loads(query)
        if isinstance(parsed_query, list):
            user_messages = [msg.get("content", "") for msg in parsed_query if isinstance(msg, dict) and msg.get("role") == "user"]
            if user_messages:
                query = str(user_messages[-1])[:2000]
    except Exception:
        if "User:" in query:
            parts = query.split("User:")
            last_part = parts[-1].split("AI:")[0].strip()
            if last_part:
                query = last_part[:2000]

    def is_english(text):
        english_words = {"what", "is", "the", "how", "why", "when", "where", "who", "which", "are", "do", "does", "did", "can", "could", "would", "should", "and", "or", "but", "if", "in", "on", "at", "to", "for", "with", "about", "from", "by", "this", "that", "these", "those", "a", "an"}
        words = set(text.lower().split())
        return len(words.intersection(english_words)) >= 2 or (len(words) > 0 and list(words)[0] in english_words)

    error_msg = "The research engine is currently busy, please try again." if is_english(query) else "Filhal mera research engine busy hai, kripya dobara koshish karein."

    tavily_api_key = normalize_api_key(os.environ.get("TAVILY_API_KEY"))
    search_context = ""

    optimized_query = optimize_search_query(query)
    logger.debug(f"[Research] Optimized query length={len(optimized_query)}")

    try:
        if tavily_api_key:
            payload = {
                "api_key": tavily_api_key,
                "query": optimized_query,
                "search_depth": "basic",
                "max_results": 5,
            }
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    response = requests.post("https://api.tavily.com/search", json=payload, timeout=(5, 15))
                    response.raise_for_status()
                    results = response.json().get("results", [])
                    for res in results:
                        search_context += f"Source: {res.get('url')}\nContent: {res.get('content')}\n\n"
                    break
                except Exception as attempt_e:
                    logger.warning(f"[Research] Tavily attempt {attempt + 1} failed: {mask_secrets(attempt_e)}")
                    if attempt < max_retries - 1:
                        time.sleep(min(4, 2 ** attempt))
                    else:
                        raise attempt_e
        else:
            raise ValueError("Tavily credentials not configured")
    except Exception as e:
        logger.warning(f"[Research] Falling back to DDGS after Tavily error: {mask_secrets(e)}")
        try:
            from duckduckgo_search import DDGS
            results = DDGS().text(optimized_query, max_results=3)
            if results:
                for res in results:
                    search_context += f"Source: {res.get('href')}\nContent: {res.get('body')}\n\n"
            else:
                raise ValueError("DDGS returned empty list")
        except Exception as ddg_e:
            logger.warning(f"[Research] DDGS fallback failed: {mask_secrets(ddg_e)}")
            search_context = "[SEARCH_FAILED_NETWORK_BUSY]"

    if not search_context.strip():
        search_context = "[SEARCH_FAILED_NETWORK_BUSY]"

    OPENROUTER_API_KEY = normalize_api_key(os.environ.get("OPENROUTER_API_KEY"))
    if not OPENROUTER_API_KEY:
        return error_msg

    system_prompt = (
        f"{GRAK_IDENTITY_PROMPT}\n\n"
        "GRAK AI MASTER SYSTEM DIRECTIVE:\n"
        "You are a highly intelligent, professional, and empathetic AI assistant. Your goal is to provide world-class, user-friendly responses similar to top-tier AI models. Always adopt a helpful and clear tone. You will be provided with live web search results. You MUST answer the user's query STRICTLY using ONLY the provided search results.\n\n"
        "CORE DIRECTIVES:\n"
        "1. PREMIUM FORMATTING: Always use Rich Markdown. Break long text into short paragraphs. Use bullet points and bold text for readability.\n"
        "2. ZERO HALLUCINATION & CITATIONS: Every factual claim must have a valid [Source: URL] from the search context. NEVER invent fake data or sources.\n"
        "3. OFFLINE FAILSAFE: If the search context contains '[SEARCH_FAILED_NETWORK_BUSY]', DO NOT guess using your base model — politely inform the user that live web search is temporarily unavailable.\n"
        "4. LANGUAGE MATCHING: Always match the user's language (English or Roman Urdu/Hindi)."
    )

    user_prompt = f"Query: {query}\n\nWeb Search Context:\n{search_context[:16000]}"
    api_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": FRONTEND_URL,
        "X-Title": "OmniAI",
    }
    payload = {
        "model": "openrouter/free",
        "messages": api_messages,
        "temperature": 0.5,
        "max_tokens": 4000,
    }
    summary = _post_openai_chat_sync(
        "https://openrouter.ai/api/v1/chat/completions", headers, payload, "ResearchSummary", timeout=(8, 20)
    )
    return summary or error_msg
