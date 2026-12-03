import asyncio
import base64
import logging
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Request, status
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from models import User, Upload
from middleware import enforce_rate_limit, get_client_ip_safe
from services.auth import get_current_user
from services.document_parser import DocumentParser
from services.security_utils import (
    MAX_UPLOAD_FILE_BYTES,
    ALLOWED_IMAGE_MIMES,
    validate_safe_filename,
    _has_valid_image_magic,
    mask_secrets,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/uploads", tags=["Uploads"])


async def _read_bounded_upload(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file in bounded chunks so memory exhaustion is impossible."""
    chunks = []
    total = 0
    chunk_size = 64 * 1024
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Uploaded file exceeds the 10 MB size limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    enforce_rate_limit("upload_user", current_user.id, getattr(settings, "UPLOAD_RATE_LIMIT_PER_MIN", 15), 60)
    enforce_rate_limit("upload_ip", get_client_ip_safe(request), getattr(settings, "UPLOAD_RATE_LIMIT_PER_MIN", 15) * 2, 60)

    safe_name = validate_safe_filename(file.filename)
    content = await _read_bounded_upload(file, MAX_UPLOAD_FILE_BYTES)
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )

    is_image = "image" in (file.content_type or "").lower() or any(
        safe_name.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
    )

    if is_image and not _has_valid_image_magic(content):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid or unsupported image file.",
        )

    try:
        extracted_text = await asyncio.to_thread(
            DocumentParser.parse_file, content, file.content_type or "", safe_name
        )
    except Exception as exc:
        logger.warning(f"[Uploads] File parsing failed safely: {mask_secrets(exc)}")
        extracted_text = None

    if is_image and not extracted_text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Could not read this image",
        )

    image_b64 = None
    if is_image:
        ct = (file.content_type or "").lower().split(";", 1)[0].strip()
        mime = ct if ct in ALLOWED_IMAGE_MIMES else "image/png"
        image_b64 = f"data:{mime};base64,{base64.b64encode(content).decode('utf-8')}"

    if not extracted_text:
        extracted_text = f"[Attached file: {safe_name}]"
    elif extracted_text.startswith("[Unsupported"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not extract text from file or unsupported format.",
        )

    upload_record = Upload(
        user_id=current_user.id,
        filename=safe_name,
        file_url=f"local://extracted/{safe_name}",
        file_type=(file.content_type or "application/octet-stream")[:128],
        storage_provider="local_memory",
    )
    db.add(upload_record)
    db.commit()
    db.refresh(upload_record)

    return {
        "id": upload_record.id,
        "filename": upload_record.filename,
        "extracted_text": extracted_text,
        "text": extracted_text,
        "image_base64": image_b64,
    }
