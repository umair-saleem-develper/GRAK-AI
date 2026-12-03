import io
import os
import logging
import concurrent.futures

try:
    from docx import Document
except Exception:
    Document = None

import PyPDF2
from services.security_utils import (
    MAX_UPLOADED_TEXT_CHARS,
    MAX_UPLOAD_FILE_BYTES,
    mask_secrets,
    normalize_api_key,
)

logger = logging.getLogger(__name__)

_MAX_PDF_PAGES = 100
_MAX_IMAGE_PIXELS = 25_000_000


class DocumentParser:
    @staticmethod
    def parse_txt(content: bytes) -> str:
        return content.decode("utf-8", errors="replace")[:MAX_UPLOADED_TEXT_CHARS]

    @staticmethod
    def parse_pdf(content: bytes) -> str:
        text = ""
        try:
            reader = PyPDF2.PdfReader(io.BytesIO(content))
            for idx, page in enumerate(reader.pages):
                if idx >= _MAX_PDF_PAGES or len(text) >= MAX_UPLOADED_TEXT_CHARS:
                    break
                extracted = page.extract_text()
                if extracted:
                    text += extracted + "\n"
        except Exception as e:
            logger.warning(f"[DocumentParser] PDF parse error: {mask_secrets(e)}")
            return "[Could not extract text from PDF document]"
        return text[:MAX_UPLOADED_TEXT_CHARS]

    @staticmethod
    def parse_docx(content: bytes) -> str:
        if Document is None:
            return "[DOCX parser unavailable]"
        text = ""
        try:
            doc = Document(io.BytesIO(content))
            for para in doc.paragraphs:
                if len(text) >= MAX_UPLOADED_TEXT_CHARS:
                    break
                text += para.text + "\n"
        except Exception as e:
            logger.warning(f"[DocumentParser] DOCX parse error: {mask_secrets(e)}")
            return "[Could not extract text from DOCX document]"
        return text[:MAX_UPLOADED_TEXT_CHARS]

    @classmethod
    def parse_image(cls, content: bytes, content_type: str, filename: str) -> str | None:
        if not content or len(content) > MAX_UPLOAD_FILE_BYTES:
            return None

        info = ""
        opt_content = content
        mime = content_type if content_type and "image/" in content_type else "image/png"

        try:
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
            img = Image.open(io.BytesIO(content))
            width, height = img.size
            if width * height > _MAX_IMAGE_PIXELS:
                logger.warning(f"[DocumentParser] Rejected oversized image dimensions: {width}x{height}")
                return None
            img_format = img.format or "IMAGE"
            info = f"[Attached Image: {filename} ({width}x{height}, {img_format})]"

            if max(width, height) > 1400:
                img_copy = img.copy()
                if img_copy.mode in ("RGBA", "LA", "P"):
                    img_copy = img_copy.convert("RGB")
                img_copy.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img_copy.save(buf, format="JPEG", quality=85)
                opt_content = buf.getvalue()
                mime = "image/jpeg"
        except Exception as img_exc:
            logger.warning(f"[DocumentParser] Image inspect warning: {mask_secrets(img_exc)}")
            info = f"[Attached Image: {filename}]"

        api_key = normalize_api_key(os.getenv("GEMINI_API_KEY"))
        if not api_key:
            logger.warning("[DocumentParser] Gemini Vision OCR unavailable: credentials missing or invalid.")
            return None

        def _do_ocr():
            try:
                from google import genai
                from google.genai import types

                http_opts = types.HttpOptions(timeout=20000, retry_options=types.HttpRetryOptions(attempts=1))
                client = genai.Client(api_key=api_key, http_options=http_opts)
                prompt = (
                    "Transcribe and extract all visible text, numbers, tables, code, labels, and details "
                    "from this image clearly, accurately, and completely."
                )
                vision_models = [
                    "gemini-3.1-flash-lite-preview",
                    "gemini-3.1-flash-lite",
                    "gemini-3.5-flash",
                    "gemini-flash-lite-latest",
                    "gemini-3-flash-preview",
                ]
                for vision_model in vision_models:
                    try:
                        res = client.models.generate_content(
                            model=vision_model,
                            contents=[
                                types.Part.from_bytes(data=opt_content, mime_type=mime),
                                prompt,
                            ],
                        )
                        txt = getattr(res, "text", None) or ""
                        if txt.strip():
                            return txt.strip()[:MAX_UPLOADED_TEXT_CHARS]
                    except Exception as model_err:
                        err_type = type(model_err).__name__
                        err_code = getattr(model_err, "code", getattr(model_err, "status_code", "UNKNOWN"))
                        logger.warning(
                            f"[DocumentParser] Vision extraction failed for model='{vision_model}': "
                            f"error_type={err_type}, status_code={err_code}"
                        )
                        continue
            except Exception as client_err:
                logger.error(
                    f"[DocumentParser] Vision client error: error_type={type(client_err).__name__}"
                )
            return None

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(_do_ocr)
                ocr_result = future.result(timeout=25.0)
                if ocr_result:
                    return f"{info}\nImage Content / OCR Transcription:\n{ocr_result}"
        except concurrent.futures.TimeoutError:
            logger.error("[DocumentParser] Gemini Vision extraction timed out after 25s")
        except Exception as exec_err:
            logger.error(f"[DocumentParser] Gemini Vision execution exception: {type(exec_err).__name__}")

        return None

    @classmethod
    def parse_file(cls, content: bytes, content_type: str, filename: str) -> str | None:
        if not content or len(content) > MAX_UPLOAD_FILE_BYTES:
            return None

        fn_lower = (filename or "").lower()
        ct_lower = (content_type or "").lower()

        if "pdf" in ct_lower or fn_lower.endswith(".pdf"):
            return cls.parse_pdf(content)
        elif "word" in ct_lower or "docx" in ct_lower or fn_lower.endswith(".docx"):
            return cls.parse_docx(content)
        elif "text" in ct_lower or any(
            fn_lower.endswith(ext)
            for ext in (".txt", ".md", ".csv", ".json", ".py", ".js", ".html", ".css", ".xml")
        ):
            return cls.parse_txt(content)
        elif "image" in ct_lower or any(
            fn_lower.endswith(ext)
            for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
        ):
            return cls.parse_image(content, content_type, filename)
        else:
            try:
                return content.decode("utf-8")[:MAX_UPLOADED_TEXT_CHARS]
            except Exception:
                return "[Unsupported file format or binary data]"
