import os
import re
import json
import asyncio
import base64
import logging
import time
import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from services.ai.identity import GRAK_VOICE_IDENTITY_PROMPT
from services.security_utils import (
    MAX_VOICE_HISTORY_TURNS,
    MAX_VOICE_TRANSCRIPT_CHARS,
    MAX_VOICE_WS_FRAME_CHARS,
    SlidingWindowRateLimiter,
    mask_secrets,
    normalize_api_key,
    sanitize_error_for_client,
    strip_control_chars,
)

logger = logging.getLogger("grak_voice")
logger.setLevel(logging.INFO)
router = APIRouter()

_voice_turn_limiter = SlidingWindowRateLimiter()

VOICE_SYSTEM = (
    f"{GRAK_VOICE_IDENTITY_PROMPT} "
    "You are a friendly and concise AI voice assistant. "
    "Always respond in 1 to 2 short conversational sentences. "
    "No markdown, no bullet points, no asterisks, no code blocks. "
    "Speak naturally as if talking to a person."
)


def _is_ws_origin_allowed(origin: str) -> bool:
    """Validate browser Origin header on WebSocket handshake if present."""
    if not origin:
        return True
    origin_clean = origin.strip().rstrip("/")
    raw_origins = os.environ.get("ALLOWED_ORIGINS", os.environ.get("CORS_ORIGINS", ""))
    if raw_origins:
        allowed = [o.strip().rstrip("/") for o in raw_origins.split(",") if o.strip()]
        if "*" in allowed or origin_clean in allowed:
            return True
    elif origin_clean in (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8001",
    ):
        return True

    regex = os.environ.get(
        "CORS_ORIGIN_REGEX",
        r"^https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.vercel\.app$",
    )
    try:
        if re.match(regex, origin_clean):
            return True
    except re.error:
        pass
    return False


# ──────────────────────────────────────────────
# FAST VOICE LLM — Groq primary, OpenRouter fallback
# ──────────────────────────────────────────────
async def generate_voice_response(messages: list, turn_id: str) -> tuple[str, str]:
    """
    Fast voice LLM path. Async HTTP, Groq primary, OpenRouter fallback.
    Returns (reply_text, provider_name).
    """
    payload = [{"role": "system", "content": VOICE_SYSTEM}] + messages[-6:]

    # ── 1. Groq (fastest) ──────────────────────────────────
    groq_key = normalize_api_key(os.environ.get("GROQ_API_KEY", ""))
    if groq_key:
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                    json={
                        "model": os.environ.get("GROQ_VOICE_MODEL", "qwen/qwen3.8-27b"),
                        "messages": payload,
                        "max_tokens": 120,
                        "temperature": 0.6,
                    },
                )
                t1 = time.time()
                if res.status_code == 200:
                    choices = res.json().get("choices") or []
                    text = (choices[0].get("message", {}).get("content") or "") if choices else ""
                    text = text.replace("**", "").replace("*", "").replace("`", "").strip()
                    if text:
                        logger.info(f"[{turn_id}] LLM=Groq/qwen latency={t1-t0:.2f}s reply={text[:60]}")
                        return text, "Groq/qwen"
                else:
                    logger.warning(f"[{turn_id}] Groq HTTP {res.status_code}")
        except Exception as e:
            logger.warning(f"[{turn_id}] Groq exception: {mask_secrets(e)}")

    # ── 2. OpenRouter fallback ─────────────────────────────
    or_key = normalize_api_key(os.environ.get("OPENROUTER_API_KEY", ""))
    if or_key:
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {or_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://grak.ai",
                    },
                    json={
                        "model": "meta-llama/llama-3.1-8b-instruct:free",
                        "messages": payload,
                        "max_tokens": 120,
                        "temperature": 0.6,
                    },
                )
                t1 = time.time()
                if res.status_code == 200:
                    choices = res.json().get("choices") or []
                    msg = choices[0].get("message", {}) if choices else {}
                    text = (msg.get("content") or msg.get("reasoning") or "").strip()
                    text = text.replace("**", "").replace("*", "").replace("`", "").strip()
                    if text:
                        logger.info(f"[{turn_id}] LLM=OR/llama latency={t1-t0:.2f}s reply={text[:60]}")
                        return text, "OpenRouter/llama"
                else:
                    logger.warning(f"[{turn_id}] OpenRouter HTTP {res.status_code}")
        except Exception as e:
            logger.warning(f"[{turn_id}] OpenRouter exception: {mask_secrets(e)}")

    # ── 3. Hard fallback ──────────────────────────────────
    logger.error(f"[{turn_id}] All LLM providers failed — using fallback reply")
    return "I'm here to help! Could you please repeat that?", "fallback"


# ──────────────────────────────────────────────
# DEEPGRAM TTS (REST) — MP3 audio
# ──────────────────────────────────────────────
async def text_to_speech_deepgram(text: str, turn_id: str) -> bytes:
    """Converts text to MP3 audio using Deepgram TTS (Aura Asteria model)."""
    api_key = normalize_api_key(os.environ.get("DEEPGRAM_API_KEY", ""))
    if not api_key:
        logger.warning(f"[{turn_id}] [TTS] Deepgram credentials missing")
        return b""
    clean_text = text.replace("**", "").replace("*", "").replace("`", "").strip()[:MAX_VOICE_TRANSCRIPT_CHARS]
    if not clean_text:
        return b""
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            res = await client.post(
                "https://api.deepgram.com/v1/speak?model=aura-asteria-en&encoding=mp3",
                headers={"Authorization": f"Token {api_key}", "Content-Type": "application/json"},
                json={"text": clean_text},
            )
            t1 = time.time()
            if res.status_code == 200:
                logger.info(f"[{turn_id}] [TTS] Generated {len(res.content)} bytes MP3 in {t1-t0:.2f}s")
                return res.content
            else:
                logger.error(f"[{turn_id}] [TTS] HTTP {res.status_code}")
                return b""
    except Exception as e:
        logger.warning(f"[{turn_id}] [TTS] Exception/Timeout: {mask_secrets(e)}")
        return b""


# ──────────────────────────────────────────────
# VOICE WEBSOCKET ENDPOINT
# ──────────────────────────────────────────────
@router.websocket("/api/voice/grak-speak")
async def voice_websocket_endpoint(websocket: WebSocket):
    origin = websocket.headers.get("origin", "")
    if not _is_ws_origin_allowed(origin):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    api_key = normalize_api_key(os.environ.get("DEEPGRAM_API_KEY", ""))
    if not api_key:
        await websocket.send_text(
            json.dumps({"type": "error", "message": sanitize_error_for_client("missing", context="voice")})
        )
        await websocket.close()
        return

    client_host = websocket.client.host if websocket.client else "unknown"
    is_active = True
    active_tts_task = None
    conversation_history = []
    turn_counter = [0]

    session_start = time.time()
    logger.info("[Voice Session] New session started.")

    await websocket.send_text(json.dumps({"type": "ready", "voiceState": "listening"}))

    async def cancel_active_response():
        nonlocal active_tts_task
        if active_tts_task and not active_tts_task.done():
            logger.info("[Voice Session] Barge-in: cancelling active response.")
            active_tts_task.cancel()
            try:
                await active_tts_task
            except asyncio.CancelledError:
                pass
            active_tts_task = None
        try:
            await websocket.send_text(json.dumps({"type": "interrupted", "voiceState": "listening"}))
        except Exception:
            pass

    async def handle_ai_turn(user_utterance: str):
        turn_counter[0] += 1
        turn_id = f"T{turn_counter[0]}"
        t_transcript = time.time()

        try:
            clean_utterance = strip_control_chars(user_utterance, allow_newlines=False).strip()
            if not clean_utterance:
                return
            clean_utterance = clean_utterance[:MAX_VOICE_TRANSCRIPT_CHARS]

            allowed, _ = _voice_turn_limiter.check_and_hit(f"voice:{client_host}", limit=20, window_seconds=60)
            if not allowed:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "message": "Too many voice requests. Please pause briefly and try again.",
                            "voiceState": "listening",
                        }
                    )
                )
                return

            await websocket.send_text(json.dumps({"type": "state", "voiceState": "thinking"}))

            conversation_history.append({"role": "user", "content": clean_utterance})
            if len(conversation_history) > MAX_VOICE_HISTORY_TURNS:
                del conversation_history[: len(conversation_history) - MAX_VOICE_HISTORY_TURNS]

            try:
                ai_reply, provider = await asyncio.wait_for(
                    generate_voice_response(conversation_history, turn_id),
                    timeout=8.0,
                )
            except asyncio.TimeoutError:
                logger.error(f"[{turn_id}] LLM timed out after 8s")
                ai_reply = "I'm thinking, give me just a moment."
                provider = "timeout"

            if not ai_reply:
                ai_reply = "I'm here — please go ahead."

            conversation_history.append({"role": "assistant", "content": ai_reply})
            if len(conversation_history) > MAX_VOICE_HISTORY_TURNS:
                del conversation_history[: len(conversation_history) - MAX_VOICE_HISTORY_TURNS]

            await websocket.send_text(
                json.dumps(
                    {
                        "type": "response",
                        "text": ai_reply,
                        "userText": clean_utterance,
                        "voiceState": "speaking",
                    }
                )
            )

            try:
                audio_bytes = await asyncio.wait_for(
                    text_to_speech_deepgram(ai_reply, turn_id),
                    timeout=15.0,
                )
            except asyncio.TimeoutError:
                logger.error(f"[{turn_id}] TTS timed out after 15s")
                audio_bytes = b""

            if audio_bytes:
                b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "audio",
                            "audio": b64_audio,
                            "format": "mp3",
                            "turnId": turn_id,
                        }
                    )
                )
            else:
                await websocket.send_text(json.dumps({"type": "playback_done", "voiceState": "listening"}))

            total = time.time() - t_transcript
            logger.info(f"[{turn_id}] Turn complete total={total:.2f}s provider={provider}")

        except asyncio.CancelledError:
            logger.info(f"[{turn_id}] Turn cancelled (barge-in).")
            raise
        except Exception as e:
            logger.error(f"[{turn_id}] Error in handle_ai_turn: {mask_secrets(e)}", exc_info=True)
            try:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "message": sanitize_error_for_client(e, context="voice"),
                            "voiceState": "listening",
                        }
                    )
                )
            except Exception:
                pass

    async def ping_browser():
        nonlocal is_active
        try:
            while is_active:
                await asyncio.sleep(20)
                if is_active:
                    try:
                        await websocket.send_text(json.dumps({"type": "ping"}))
                    except Exception:
                        is_active = False
                        break
        except asyncio.CancelledError:
            pass

    async def receive_loop():
        nonlocal is_active, active_tts_task
        try:
            while is_active:
                message = await websocket.receive()
                raw_text = message.get("text")
                if raw_text:
                    if len(raw_text) > MAX_VOICE_WS_FRAME_CHARS:
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "type": "error",
                                    "message": "Voice message is too long.",
                                    "voiceState": "listening",
                                }
                            )
                        )
                        continue

                    try:
                        data = json.loads(raw_text)
                        if not isinstance(data, dict):
                            continue
                        msg_type = data.get("type")

                        if msg_type == "transcript":
                            transcript = strip_control_chars(str(data.get("text", "")), allow_newlines=False).strip()
                            is_final = bool(data.get("isFinal", False))
                            if len(transcript) > MAX_VOICE_TRANSCRIPT_CHARS:
                                transcript = transcript[:MAX_VOICE_TRANSCRIPT_CHARS]

                            if transcript:
                                if active_tts_task and not active_tts_task.done():
                                    await cancel_active_response()

                                await websocket.send_text(
                                    json.dumps({"type": "transcript", "text": transcript, "isFinal": is_final})
                                )

                                if is_final:
                                    if active_tts_task and not active_tts_task.done():
                                        active_tts_task.cancel()
                                    active_tts_task = asyncio.create_task(handle_ai_turn(transcript))

                        elif msg_type == "barge_in":
                            await cancel_active_response()

                        elif msg_type == "playback_finished":
                            await websocket.send_text(json.dumps({"type": "state", "voiceState": "listening"}))

                        elif msg_type == "pong":
                            pass

                        elif msg_type == "close":
                            is_active = False
                            break

                    except json.JSONDecodeError:
                        pass

        except WebSocketDisconnect:
            logger.info("[Voice Session] WebSocket disconnected by client.")
            is_active = False
        except Exception as e:
            logger.debug(f"[Voice Session] receive_loop ended: {mask_secrets(e)}")
            is_active = False

    try:
        await asyncio.gather(receive_loop(), ping_browser(), return_exceptions=True)
    finally:
        is_active = False
        if active_tts_task and not active_tts_task.done():
            active_tts_task.cancel()
        elapsed = time.time() - session_start
        logger.info(f"[Voice Session] Session ended after {elapsed:.1f}s.")
