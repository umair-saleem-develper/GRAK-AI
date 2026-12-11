import os
import logging
import uuid
from typing import List, Literal, Optional
from dotenv import load_dotenv

os.environ.setdefault("WRAPT_DISABLE_EXTENSIONS", "true")
load_dotenv(override=True)

import sentry_sdk
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from config import settings
from database import Base, engine
from middleware import enforce_rate_limit, get_client_ip_safe, setup_middlewares
from services.ai_engine import (
    PROVIDER_DIAGNOSTICS,
    check_provider_health,
    generate_text,
    get_provider_config_snapshot,
    get_startup_provider_summary,
    hybrid_web_research,
)
from services.auth import get_current_user
from services.document_generator import create_powerpoint_presentation, create_word_document
from services.firebase_service import init_firebase
from services.huggingface import generate_image as hf_generate_image
from services.security_utils import mask_secrets, sanitize_error_for_client

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logger.info(get_startup_provider_summary())

# Init Firebase safely (never crashes startup if credentials missing)
init_firebase()

if getattr(settings, "SENTRY_DSN", None):
    sentry_sdk.init(dsn=settings.SENTRY_DSN)

try:
    Base.metadata.create_all(bind=engine)
except Exception as db_init_err:
    logger.warning(f"[Startup] Database auto-migration warning: {mask_secrets(db_init_err)}")

app = FastAPI(title="OmniAI Backend")


# ── Global Safe Exception Handlers ────────────────────────────────────────────
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Return clean 422 details without reflecting giant base64 inputs or internal tracebacks."""
    safe_errors = []
    for err in exc.errors()[:10]:
        safe_errors.append(
            {
                "loc": err.get("loc", []),
                "msg": str(err.get("msg", "Invalid input"))[:200],
                "type": err.get("type", "value_error"),
            }
        )
    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "detail": safe_errors,
            "error": "validation_error",
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Log full traceback server-side only; never expose stack traces or config to callers."""
    logger.exception(f"[UnhandledError] {request.method} {request.url.path}: {mask_secrets(exc)}")
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "detail": "An internal server error occurred. Please try again.",
            "error": "internal_server_error",
        },
    )


# ── Dynamic CORS with anchored Vercel regex ──────────────────────────────────
raw_origins = os.environ.get("ALLOWED_ORIGINS", os.environ.get("CORS_ORIGINS", ""))
if raw_origins:
    allowed_origins = [orig.strip() for orig in raw_origins.split(",") if orig.strip()]
else:
    allowed_origins = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8001",
    ]

wildcard_cors = "*" in allowed_origins
allow_origin_regex = (
    None
    if wildcard_cors
    else os.environ.get(
        "CORS_ORIGIN_REGEX",
        r"^https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.vercel\.app$",
    )
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=allow_origin_regex,
    allow_credentials=not wildcard_cors,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)

setup_middlewares(app)

# Static downloads
DOWNLOADS_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOADS_DIR, exist_ok=True)
app.mount("/downloads", StaticFiles(directory=DOWNLOADS_DIR), name="downloads")
app.mount("/api/images", StaticFiles(directory=DOWNLOADS_DIR), name="api_images")

from routers.auth import router as auth_router
from routers.conversations import router as conv_router
from routers.messages import router as messages_router
from routers.uploads import router as uploads_router
from routers.voice import router as voice_router

app.include_router(auth_router)
app.include_router(conv_router)
app.include_router(messages_router)
app.include_router(uploads_router)
app.include_router(voice_router)


class ChatMessage(BaseModel):
    role: str = Field(..., max_length=32)
    content: str = Field(..., max_length=50_000)
    image_base64: Optional[str] = Field(default=None, max_length=14_000_000)
    images: Optional[List[str]] = None


class ChatRequest(BaseModel):
    messages: List[ChatMessage]


class ImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)


class DocumentRequest(BaseModel):
    topic: str = Field(..., min_length=1, max_length=1000)
    doc_type: Literal["word", "ppt"]


class ResearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)


def _build_diagnostics_payload() -> dict:
    """Return per-provider key presence, active models, and sanitized probe errors."""
    snap = get_provider_config_snapshot()
    result = {}
    for k, v in PROVIDER_DIAGNOSTICS.items():
        cfg = snap.get(k, {})
        result[k] = {
            "status": v.get("status", "Unknown"),
            "network": v.get("network", "Unknown"),
            "last_check": v.get("last_check", "Never"),
            "key_configured": cfg.get("key_configured", v.get("key_configured", False)),
            "model": cfg.get("model", v.get("model", "unknown")),
            "probe_error": v.get("probe_error"),
        }
    return result


@app.get("/api/diagnostics")
def get_diagnostics(request: Request, current_user=Depends(get_current_user)):
    enforce_rate_limit("diag_read", current_user.id, 15, 60)
    return _build_diagnostics_payload()


@app.post("/api/diagnostics/refresh")
def refresh_diagnostics(request: Request, current_user=Depends(get_current_user)):
    enforce_rate_limit("diag_refresh", current_user.id, 5, 60)
    enforce_rate_limit("diag_refresh_ip", get_client_ip_safe(request), 10, 60)
    check_provider_health()
    return _build_diagnostics_payload()


@app.get("/health")
def health_check():
    """Production health check endpoint for Render/uptime monitoring."""
    return {"status": "ok", "service": "OmniAI Backend"}


@app.get("/")
def read_root():
    return {"success": True, "data": {"status": "OmniAI Backend is running"}, "error": None}


@app.post("/api/research")
def research_endpoint(request: Request, req: ResearchRequest, current_user=Depends(get_current_user)):
    enforce_rate_limit("research_user", current_user.id, 15, 60)
    try:
        reply = hybrid_web_research(req.query)
        return {"success": True, "data": {"reply": reply}, "error": None}
    except Exception as e:
        logger.exception(f"[Research] /api/research failed: {mask_secrets(e)}")
        raise HTTPException(
            status_code=500,
            detail=sanitize_error_for_client(e, context="research"),
        )


@app.post("/api/image")
def generate_image(request: Request, req: ImageRequest, current_user=Depends(get_current_user)):
    enforce_rate_limit("image_user", current_user.id, getattr(settings, "IMAGE_RATE_LIMIT_PER_MIN", 8), 60)
    filename = f"image_{uuid.uuid4().hex}.png"
    filepath = os.path.join(DOWNLOADS_DIR, filename)
    success = hf_generate_image(req.prompt, filepath)

    if success:
        return {"success": True, "data": {"image_url": f"/downloads/{filename}"}, "error": None}
    raise HTTPException(
        status_code=503,
        detail=sanitize_error_for_client("unavailable", context="image"),
    )


@app.post("/api/document")
def generate_document(request: Request, req: DocumentRequest, current_user=Depends(get_current_user)):
    enforce_rate_limit("document_user", current_user.id, 10, 60)
    try:
        prompt = f"Generate a comprehensive and structured outline or content about: {req.topic}"
        content = generate_text(prompt)

        file_id = uuid.uuid4().hex
        if req.doc_type == "ppt":
            filename = f"presentation_{file_id}.pptx"
            filepath = os.path.join(DOWNLOADS_DIR, filename)
            create_powerpoint_presentation(req.topic, content, filepath)
        else:
            filename = f"document_{file_id}.docx"
            filepath = os.path.join(DOWNLOADS_DIR, filename)
            create_word_document(req.topic, content, filepath)

        data = {
            "file_url": f"/downloads/{filename}",
            "message": f"{req.doc_type.upper()} generated successfully.",
        }
        return {"success": True, "data": data, "error": None}
    except Exception as e:
        logger.exception(f"[Document] /api/document failed: {mask_secrets(e)}")
        raise HTTPException(status_code=500, detail="Document generation could not be completed. Please try again.")


@app.post("/api/research_web")
def research_web(request: Request, req: ResearchRequest, current_user=Depends(get_current_user)):
    enforce_rate_limit("research_user", current_user.id, 15, 60)
    try:
        response_text = hybrid_web_research(req.query)
        return {"success": True, "data": {"reply": response_text}, "error": None}
    except Exception as e:
        logger.exception(f"[Research] /api/research_web failed: {mask_secrets(e)}")
        raise HTTPException(
            status_code=500,
            detail=sanitize_error_for_client(e, context="research"),
        )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8001))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
