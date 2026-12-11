import asyncio
import json
import logging
import re
import time
from typing import Any, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from config import settings
from database import SessionLocal, get_db
from middleware import enforce_rate_limit, get_client_ip_safe
from models import AIUsage, Conversation, Message, User
from services.ai.gateway import AIGateway
from services.ai.identity import GRAK_IDENTITY_PROMPT
from services.ai_engine import try_generate_text
from services.auth import get_current_user
from services.image_studio import (
    extract_latest_generated_image,
    generate_or_edit_image,
    is_followup_edit_request,
    is_long_detailed_prompt,
    sanitize_block_prompt,
)
from services.intent_router import (
    INTENT_CODE,
    INTENT_IMAGE_GENERATION,
    INTENT_TEXT,
    INTENT_VISUAL_EXPLANATION,
    detect_intent,
)
from services.security_utils import (
    MAX_CHAT_CONTENT_CHARS,
    MAX_CONVERSATION_ID_LEN,
    MAX_IMAGE_BASE64_CHARS,
    MAX_UPLOADED_TEXT_CHARS,
    MAX_URL_LENGTH,
    decode_base64_image,
    is_valid_conversation_id,
    is_valid_image_edit_ref,
    mask_secrets,
    sanitize_error_for_client,
    strip_control_chars,
)
from services.visual_enrichment import build_visual_system_prompt, get_visual_enrichment

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["Chat"])
gateway = AIGateway()


class MessageRequest(BaseModel):
    conversation_id: Optional[str] = Field(default=None, max_length=MAX_CONVERSATION_ID_LEN)
    content: str = Field(default="", max_length=MAX_CHAT_CONTENT_CHARS)
    uploaded_text: Optional[str] = Field(default=None, max_length=MAX_UPLOADED_TEXT_CHARS)
    image_base64: Optional[str] = Field(default=None, max_length=MAX_IMAGE_BASE64_CHARS)
    edit_image_url: Optional[str] = Field(default=None, max_length=MAX_URL_LENGTH)
    mode: Optional[Literal["create_image", "chat"]] = None

    @field_validator("mode", mode="before")
    @classmethod
    def normalize_mode(cls, v: Any) -> Any:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped or None
        return v

    @field_validator("conversation_id")
    @classmethod
    def check_conversation_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if not is_valid_conversation_id(v):
            raise ValueError("Invalid conversation identifier")
        return v.strip()

    @field_validator("content")
    @classmethod
    def sanitize_content(cls, v: str) -> str:
        return strip_control_chars(v or "", allow_newlines=True)

    @field_validator("uploaded_text")
    @classmethod
    def sanitize_uploaded_text(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return strip_control_chars(v, allow_newlines=True)

    @field_validator("image_base64")
    @classmethod
    def validate_inline_image(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        decoded, _, err = decode_base64_image(v)
        if err or not decoded:
            raise ValueError(err or "Invalid inline image payload")
        return v.strip()

    @field_validator("edit_image_url")
    @classmethod
    def validate_edit_ref(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        cleaned = strip_control_chars(v, allow_newlines=False).strip()
        ok, reason = is_valid_image_edit_ref(cleaned)
        if not ok:
            raise ValueError(reason or "Unsupported or unsafe image reference")
        return cleaned

    @model_validator(mode="after")
    def require_non_empty_message(self):
        has_content = bool(self.content and self.content.strip())
        has_uploaded = bool(self.uploaded_text and self.uploaded_text.strip())
        has_image = bool(self.image_base64)
        if not (has_content or has_uploaded or has_image):
            raise ValueError("Message content or attachment is required")
        return self


def _persist_assistant_message_safe(
    conversation_id: str,
    user_id: str,
    content: str,
    provider: str,
    model: str,
    total_tokens: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency: float = 0.0,
    record_usage: bool = True,
) -> None:
    """Persist assistant turn & usage in a short-lived DB session without crashing SSE streams."""
    db_sess = SessionLocal()
    try:
        assistant_msg = Message(
            conversation_id=conversation_id,
            role="assistant",
            content=content,
            provider=provider,
            model=model,
            tokens_used=total_tokens,
        )
        db_sess.add(assistant_msg)

        conv = db_sess.query(Conversation).filter(Conversation.id == conversation_id).first()
        if conv:
            from sqlalchemy.sql import func

            conv.updated_at = func.now()

        if record_usage:
            usage = AIUsage(
                user_id=user_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                provider=provider or "none",
                model=model or "unknown",
                latency=latency,
                estimated_cost=0.0,
            )
            db_sess.add(usage)

        db_sess.commit()
    except Exception:
        logger.warning(f"[ChatDB] Could not persist assistant turn for conv={conversation_id}", exc_info=True)
        try:
            db_sess.rollback()
        except Exception:
            pass
    finally:
        db_sess.close()


async def async_generate_title_task(conversation_id: str, first_message: str):
    db = SessionLocal()
    try:
        conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
        if not conv:
            return

        prompt = (
            "Generate a very short, plain text title (max 5 words) for a chat starting with: "
            f"{(first_message or '')[:200]}"
        )
        messages = [{"role": "user", "content": prompt}]

        try:
            response = await asyncio.wait_for(gateway.chat(messages, apply_identity=False), timeout=15.0)
            title = (response.content or "").strip().replace('"', "").replace("`", "").replace("*", "")
            title = strip_control_chars(title, allow_newlines=False)
            if len(title) > 50:
                title = title[:47] + "..."
            if title:
                conv.title = title
                db.commit()
        except Exception:
            logger.debug(f"[ChatTitle] Skipping background title generation for conv={conversation_id}")
    finally:
        db.close()


@router.post("/stream")
async def send_message(
    request: Request,
    msg_req: MessageRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Handles streaming AI response & image generation with strict input validation,
    per-user rate limits, provider failure isolation, and sanitized errors.
    """
    client_ip = get_client_ip_safe(request)
    is_explicit_image = msg_req.mode == "create_image" or bool(msg_req.edit_image_url)
    if is_explicit_image:
        enforce_rate_limit("image_user", current_user.id, getattr(settings, "IMAGE_RATE_LIMIT_PER_MIN", 8), 60)

    enforce_rate_limit("chat_user", current_user.id, getattr(settings, "CHAT_RATE_LIMIT_PER_MIN", 30), 60)
    enforce_rate_limit("chat_ip", client_ip, getattr(settings, "CHAT_RATE_LIMIT_PER_MIN", 30) * 2, 60)

    # 1. Lazy Initialization of Conversation
    conversation_id = msg_req.conversation_id
    is_new_conversation = False

    if not conversation_id:
        conv = Conversation(user_id=current_user.id, title="New Chat")
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conversation_id = conv.id
        is_new_conversation = True
    else:
        conv = (
            db.query(Conversation)
            .filter(
                Conversation.id == conversation_id,
                Conversation.user_id == current_user.id,
                Conversation.deleted_at == None,
            )
            .first()
        )
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")

    # 2. Save User Message
    full_content = msg_req.content
    if msg_req.uploaded_text:
        user_query = (
            msg_req.content.strip()
            if msg_req.content and msg_req.content.strip()
            else "Please review, analyze, and explain this attached image/file."
        )
        full_content = f"Attached Document Context:\n{msg_req.uploaded_text}\n\nUser Message: {user_query}"

    user_msg = Message(
        conversation_id=conversation_id,
        role="user",
        content=full_content,
        image_base64=msg_req.image_base64,
    )
    db.add(user_msg)
    db.commit()
    db.refresh(user_msg)

    if is_new_conversation:
        background_tasks.add_task(async_generate_title_task, conversation_id, msg_req.content)

    # 3. Retrieve Conversation History (Last 10 messages)
    history_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(10)
        .all()
    )
    history_msgs.reverse()

    prior_history = [m for m in history_msgs if m.id != user_msg.id]
    recent_history_context = [{"role": m.role, "content": m.content} for m in history_msgs]

    # Mode: Direct Image Creation OR Explicit "Edit" Button Target
    if is_explicit_image:
        source_image_ref = msg_req.edit_image_url
        source_image_b64 = msg_req.image_base64
        prior_prompt = None

        if not source_image_ref and not source_image_b64:
            followup = is_followup_edit_request(msg_req.content, prior_history, mode="create_image")
            if followup:
                source_image_ref, prior_prompt = followup
        elif source_image_ref:
            latest = extract_latest_generated_image(prior_history)
            if latest:
                prior_prompt = latest[1]

        logger.info(
            f"[CreateImageMode] mode={msg_req.mode} edit_target={bool(source_image_ref or source_image_b64)} "
            f"lines={len(msg_req.content.splitlines())} raw_prompt='{msg_req.content[:80]}'"
        )

        async def direct_image_generator():
            yield f"data: {json.dumps({'type': 'meta', 'conversation_id': conversation_id})}\n\n"
            t0 = time.time()

            nv_result = None
            try:
                gen_task = asyncio.create_task(
                    generate_or_edit_image(
                        prompt=msg_req.content,
                        source_image_ref=source_image_ref,
                        source_image_b64=source_image_b64,
                        prior_prompt=prior_prompt,
                    )
                )
                deadline = time.monotonic() + 120.0
                while not gen_task.done():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        gen_task.cancel()
                        nv_result = {
                            "success": False,
                            "error": sanitize_error_for_client("timeout", context="image"),
                            "provider": "none",
                            "model": "none",
                            "fallback": True,
                            "edited": bool(source_image_ref or source_image_b64),
                        }
                        break
                    try:
                        await asyncio.wait_for(asyncio.shield(gen_task), timeout=min(1.0, remaining))
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"

                if nv_result is None:
                    nv_result = await gen_task
            except Exception as exc:
                logger.exception(f"[CreateImageMode] Unhandled image studio failure: {mask_secrets(exc)}")
                nv_result = {
                    "success": False,
                    "error": sanitize_error_for_client(exc, context="image"),
                    "provider": "none",
                    "model": "none",
                    "fallback": True,
                    "edited": bool(source_image_ref or source_image_b64),
                }

            provider = nv_result.get("provider", "none")
            model_used = nv_result.get("model", "unknown")
            fallback = nv_result.get("fallback", False)
            edited = nv_result.get("edited", False)
            logger.info(
                f"[CreateImageMode] RESULT provider={provider} model={model_used} "
                f"edited={edited} fallback={fallback} success={nv_result.get('success')}"
            )

            yield f"data: {json.dumps({'type': 'provider', 'provider': provider, 'model': model_used, 'fallback': fallback, 'edited': edited})}\n\n"

            if nv_result.get("success") and nv_result.get("url"):
                safe_card_prompt = sanitize_block_prompt(nv_result.get("prompt", msg_req.content))
                img_block = (
                    f":::generated-image\n"
                    f"image: {nv_result['url']}\n"
                    f"prompt: {safe_card_prompt}\n"
                    f":::\n"
                )
                yield f"data: {json.dumps({'type': 'chunk', 'content': img_block})}\n\n"
                _persist_assistant_message_safe(
                    conversation_id=conversation_id,
                    user_id=current_user.id,
                    content=img_block,
                    provider=provider,
                    model=model_used,
                    latency=time.time() - t0,
                    record_usage=False,
                )
            else:
                err_text = sanitize_error_for_client(nv_result.get("error"), context="image")
                yield f"data: {json.dumps({'type': 'chunk', 'content': err_text})}\n\n"
                _persist_assistant_message_safe(
                    conversation_id=conversation_id,
                    user_id=current_user.id,
                    content=err_text,
                    provider=provider,
                    model=model_used,
                    latency=time.time() - t0,
                    record_usage=False,
                )

            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            direct_image_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # 3.5 Intent Detection & Context Resolution
    try:
        classification = detect_intent(msg_req.content, recent_history_context)
    except Exception as intent_err:
        logger.warning(f"[ChatIntent] Intent classification failed cleanly: {mask_secrets(intent_err)}")
        classification = {"intent": INTENT_TEXT, "prompt": msg_req.content}

    intent_type = classification.get("intent", INTENT_TEXT)
    logger.info(f"[ChatIntent] Query: '{msg_req.content[:60]}' => Intent: {intent_type}")

    deterministic_hero_block = ""
    visual_enrichment = None

    chat_edit_target = None
    if intent_type != INTENT_CODE and prior_history:
        last_msg = prior_history[-1]
        if getattr(last_msg, "role", None) == "assistant" and ":::generated-image" in (getattr(last_msg, "content", "") or ""):
            try:
                chat_edit_target = is_followup_edit_request(msg_req.content, prior_history, mode=None)
                if chat_edit_target:
                    intent_type = INTENT_IMAGE_GENERATION
            except Exception as exc:
                logger.warning(f"[ChatIntent] Follow-up edit detection error: {mask_secrets(exc)}")

    if intent_type == INTENT_IMAGE_GENERATION:
        enforce_rate_limit("image_user", current_user.id, getattr(settings, "IMAGE_RATE_LIMIT_PER_MIN", 8), 60)

        is_long = is_long_detailed_prompt(msg_req.content)
        target_prompt = msg_req.content if (is_long or chat_edit_target) else classification.get("prompt", msg_req.content)
        is_diag = classification.get("is_diagram", False) and not chat_edit_target
        source_ref = chat_edit_target[0] if chat_edit_target else None
        prior_p = chat_edit_target[1] if chat_edit_target else None

        try:
            ai_img_result = await asyncio.wait_for(
                generate_or_edit_image(
                    prompt=target_prompt,
                    source_image_ref=source_ref,
                    source_image_b64=msg_req.image_base64,
                    prior_prompt=prior_p,
                    is_diagram=is_diag,
                ),
                timeout=120.0,
            )
            if isinstance(ai_img_result, dict) and ai_img_result.get("success") and ai_img_result.get("url"):
                safe_card_prompt = sanitize_block_prompt(ai_img_result.get("prompt", target_prompt))
                deterministic_hero_block = f""":::generated-image
image: {ai_img_result['url']}
prompt: {safe_card_prompt}
:::

"""
            else:
                logger.warning(f"[ImageGeneration] Generation failed safely: {mask_secrets((ai_img_result or {}).get('error'))}")
        except Exception as img_exc:
            logger.warning(f"[ImageGeneration] Isolated image exception in text chat: {mask_secrets(img_exc)}", exc_info=True)

    elif intent_type == INTENT_VISUAL_EXPLANATION:
        try:
            visual_enrichment = await asyncio.wait_for(
                get_visual_enrichment(msg_req.content, gateway, recent_history_context),
                timeout=20.0,
            )
        except Exception as e:
            logger.warning(f"[VisualEnrichment] Lookup failed cleanly: {mask_secrets(e)}")

    # Build system instructions combining central Grak AI identity with response formatting
    system_instruction = f"""{GRAK_IDENTITY_PROMPT}

You are a smart, warm, and capable AI collaborator. Follow these formatting and communication rules on every response:

1. LANGUAGE & TONE ADAPTATION:
   - Automatically match the user's language and style.
   - If the user writes in Roman Urdu (e.g., "muja samjhao", "ye kasa kaam karta ha"), respond in clear, natural, easy-to-understand Roman Urdu mixed with standard English technical terms.
   - If the user writes in English, respond in clear, natural, everyday English.
   - Never use stiff, robotic, or overly academic jargon. Talk like a helpful, knowledgeable friend and senior engineer.

2. CONVERSATION MEMORY & CONTEXT:
   - Always read the previous messages in the conversation before answering.
   - When the user asks a short follow-up, connect it directly to the topic from the previous turn.
   - If the user's request is ambiguous or missing a topic, ask 1-2 short, polite clarifying questions with concrete options.

3. A-TO-Z RESPONSE STRUCTURE (STRUCTURED MARKDOWN):
   - Direct Opening (1-2 Sentences): Start directly with the clear answer or outcome.
   - Section Headings (`###`): Use `###` headings for multi-part explanations.
   - Parallel Bullet Points with Bold Lead-Ins: Start bullets with a **Bold Key Term**: concise explanation.
   - Numbered Step-by-Step Guides for workflows.
   - Clean Code Blocks with language tags when showing code.
   - Actionable Next Step (1 Sentence) at the end of complex explanations."""

    if intent_type == INTENT_IMAGE_GENERATION:
        if deterministic_hero_block:
            system_instruction += f"""\n\nAI IMAGE GENERATION MODE:
You have just generated and displayed an AI visual of '{classification.get('prompt', msg_req.content)}'.
The generated visual card is ALREADY rendered at the top of the chat.
Now provide a helpful, warm breakdown explaining the key elements, visual design, and details shown in this image.
NEVER say 'I cannot provide images' or 'I am a text-based AI'. The image is already generated and displayed."""
        else:
            system_instruction += f"""\n\nAI IMAGE GENERATION NOTICE:
The AI image generation engine encountered a temporary timeout or connection issue.
Explain the topic '{classification.get('prompt', msg_req.content)}' clearly and politely mention that image generation had a temporary delay and the user can click retry to regenerate."""

    elif intent_type == INTENT_VISUAL_EXPLANATION and visual_enrichment:
        system_instruction += "\n\n" + build_visual_system_prompt(visual_enrichment)

    elif intent_type == INTENT_CODE:
        system_instruction += "\n\nCODING ASSISTANT MODE: Provide clean, idiomatic, well-commented code blocks. Keep introductory/closing remarks concise. Do NOT generate or look for images."

    elif intent_type == INTENT_TEXT:
        system_instruction += "\n\nTEXT EXPLANATION MODE: Answer directly, clearly, and concisely. Do NOT invoke image search, diagrams, or placeholder visual blocks."

    formatted_history = [{"role": "system", "content": system_instruction}]
    for m in history_msgs:
        formatted_history.append({
            "role": m.role,
            "content": m.content,
            "image_base64": getattr(m, "image_base64", None),
        })

    async def sse_generator():
        yield f"data: {json.dumps({'type': 'meta', 'conversation_id': conversation_id})}\n\n"

        full_assistant_response = ""
        final_model = ""
        final_provider = ""
        total_tokens = 0
        prompt_tokens = 0
        completion_tokens = 0

        hero_yielded = False
        if deterministic_hero_block:
            full_assistant_response += deterministic_hero_block
            yield f"data: {json.dumps({'type': 'chunk', 'content': deterministic_hero_block})}\n\n"
            hero_yielded = True

        buffering_prefix = hero_yielded
        prefix_buffer = ""
        start_time = time.time()
        last_chunk = None

        try:
            stream = gateway.stream(formatted_history)
            sent_provider_event = False
            async for chunk in stream:
                last_chunk = chunk
                if await request.is_disconnected():
                    break

                if not sent_provider_event and chunk.provider and chunk.provider != "none":
                    provider_payload = {
                        "type": "provider",
                        "provider": chunk.provider,
                        "fallback": getattr(chunk, "fallback", False),
                    }
                    yield f"data: {json.dumps(provider_payload)}\n\n"
                    sent_provider_event = True

                if chunk.provider == "none" and chunk.is_done and not full_assistant_response.strip():
                    fallback_msgs = [m for m in formatted_history if m.get("role") != "system"]
                    engine_reply = await asyncio.to_thread(
                        try_generate_text,
                        fallback_msgs or [{"role": "user", "content": msg_req.content}],
                    )
                    if engine_reply:
                        final_provider = "ai_engine"
                        final_model = "fallback"
                        if not sent_provider_event:
                            yield f"data: {json.dumps({'type': 'provider', 'provider': 'ai_engine', 'fallback': True})}\n\n"
                            sent_provider_event = True
                        full_assistant_response += engine_reply
                        yield f"data: {json.dumps({'type': 'chunk', 'content': engine_reply})}\n\n"
                        continue

                if chunk.content:
                    if buffering_prefix:
                        prefix_buffer += chunk.content
                        if prefix_buffer.strip().startswith((":::visual-hero", ":::generated-image")):
                            end_match = re.search(r":::(visual-hero|generated-image)\s*[\s\S]*?:::\s*", prefix_buffer)
                            if end_match:
                                remaining = prefix_buffer[end_match.end():]
                                buffering_prefix = False
                                prefix_buffer = ""
                                if remaining:
                                    full_assistant_response += remaining
                                    yield f"data: {json.dumps({'type': 'chunk', 'content': remaining})}\n\n"
                            elif len(prefix_buffer) > 600:
                                buffering_prefix = False
                                full_assistant_response += prefix_buffer
                                yield f"data: {json.dumps({'type': 'chunk', 'content': prefix_buffer})}\n\n"
                                prefix_buffer = ""
                        elif len(prefix_buffer.strip()) > 15:
                            buffering_prefix = False
                            full_assistant_response += prefix_buffer
                            yield f"data: {json.dumps({'type': 'chunk', 'content': prefix_buffer})}\n\n"
                            prefix_buffer = ""
                    else:
                        full_assistant_response += chunk.content
                        yield f"data: {json.dumps({'type': 'chunk', 'content': chunk.content})}\n\n"

            if buffering_prefix and prefix_buffer:
                clean_rem = re.sub(r":::(visual-hero|generated-image)\s*[\s\S]*?:::\s*", "", prefix_buffer)
                if clean_rem:
                    full_assistant_response += clean_rem
                    yield f"data: {json.dumps({'type': 'chunk', 'content': clean_rem})}\n\n"

            if last_chunk is not None and last_chunk.is_done and not final_provider:
                final_model = last_chunk.model
                final_provider = last_chunk.provider
                total_tokens = last_chunk.total_tokens
                prompt_tokens = last_chunk.prompt_tokens
                completion_tokens = last_chunk.completion_tokens

            latency = time.time() - start_time
            if not full_assistant_response.strip():
                full_assistant_response = "[Response was empty or interrupted. Please try again.]"

            _persist_assistant_message_safe(
                conversation_id=conversation_id,
                user_id=current_user.id,
                content=full_assistant_response,
                provider=final_provider or "none",
                model=final_model or "unknown",
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency=latency,
                record_usage=True,
            )
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        except Exception as e:
            logger.exception(f"[ChatStream] Stream generation failed cleanly: {mask_secrets(e)}")
            safe_err = sanitize_error_for_client(e, context="chat")
            _persist_assistant_message_safe(
                conversation_id=conversation_id,
                user_id=current_user.id,
                content=safe_err,
                provider="error",
                model="error",
                record_usage=False,
            )
            yield f"data: {json.dumps({'type': 'error', 'content': safe_err})}\n\n"

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
