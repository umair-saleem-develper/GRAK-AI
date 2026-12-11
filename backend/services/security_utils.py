"""
security_utils.py — Centralized security validation, secret redaction,
SSRF protection, safe error sanitization, and sliding-window rate limiting
for Grak AI backend.
"""

import os
import re
import time
import base64
import socket
import ipaddress
import threading
import urllib.parse
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

# ── Input & Payload Limits ────────────────────────────────────────────────────
MAX_CHAT_CONTENT_CHARS = 50_000
MAX_IMAGE_PROMPT_CHARS = 30_000
MAX_UPLOADED_TEXT_CHARS = 100_000
MAX_IMAGE_BASE64_CHARS = 14_000_000      # ~10 MB binary once decoded
MAX_IMAGE_RAW_BYTES = 10 * 1024 * 1024   # 10 MB
MAX_UPLOAD_FILE_BYTES = 10 * 1024 * 1024 # 10 MB
MAX_URL_LENGTH = 2048
MAX_CONVERSATION_ID_LEN = 128
MAX_TITLE_LEN = 200
MAX_SEARCH_QUERY_LEN = 200
MAX_VOICE_WS_FRAME_CHARS = 8192
MAX_VOICE_TRANSCRIPT_CHARS = 2000
MAX_VOICE_HISTORY_TURNS = 20

MIN_IMAGE_DIM = 256
MAX_IMAGE_DIM = 2048

ALLOWED_IMAGE_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
})

ALLOWED_CHAT_MODES = frozenset({None, "create_image", "chat"})

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "host.docker.internal",
    "gateway.docker.internal",
})

_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".lan",
    ".home",
    ".arpa",
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_SAFE_LOCAL_IMAGE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.(png|jpg|jpeg|webp|gif)$",
    re.IGNORECASE,
)

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Patterns to scrub secrets from server-side logs and any diagnostic text
_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"nvapi-[A-Za-z0-9_-]{6,}"), "nvapi-***"),
    (re.compile(r"AIzaSy[A-Za-z0-9_-]{6,}"), "AIzaSy***"),
    (re.compile(r"AQ\.[A-Za-z0-9._-]{8,}"), "AQ.***"),
    (re.compile(r"gsk_[A-Za-z0-9_-]{6,}"), "gsk_***"),
    (re.compile(r"sk-or-(?:v1-)?[A-Za-z0-9_-]{6,}"), "sk-or-***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{10,}"), "sk-***"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]{8,}"), "ya29.***"),
    (re.compile(r"\b(Bearer|Token)\s+[A-Za-z0-9._-]{6,}", re.IGNORECASE), r"\1 ***"),
    (
        re.compile(
            r"""\b(api_key|apikey|api-key|token|secret|password|x-api-key)\s*([:=])\s*(['"]?)[^\s"',}&]{6,}\3""",
            re.IGNORECASE,
        ),
        r"\1\2***",
    ),
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def mask_secrets(text: Any) -> str:
    """Redact API keys, bearer tokens, and secret credentials from log strings."""
    if text is None:
        return ""
    s = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        s = pattern.sub(repl, s)
    return s


def format_text_llm_fail_log(provider: str, model: str, err: Any) -> str:
    """Format a standardized, secret-safe `[TEXT_LLM_FAIL]` diagnostic log line."""
    err_type = type(err).__name__ if isinstance(err, BaseException) else "Error"
    status = getattr(err, "status_code", None) or getattr(err, "code", None)
    if status is None:
        resp = getattr(err, "response", None)
        status = getattr(resp, "status_code", None)
    raw_msg = mask_secrets(err)
    if status is None:
        m = re.search(r"\b(400|401|403|404|408|410|422|429|500|502|503|504)\b", raw_msg)
        status = m.group(1) if m else "none"
    reason = _CONTROL_CHARS_RE.sub("", raw_msg).replace("\r", " ").replace("\n", " ").strip()[:240]
    return (
        f"[TEXT_LLM_FAIL] provider={provider} model={model} "
        f"error_type={err_type} status={status} reason={reason}"
    )


def sanitize_error_for_client(err: Any, context: str = "service") -> str:
    """
    Convert any internal exception, HTTP status, or provider error string into a
    clean, user-friendly message without leaking env variable names, raw HTTP
    bodies, API keys, endpoints, internal model names, or tracebacks.
    """
    msg = str(err or "").lower()

    if any(k in msg for k in ("429", "rate-limit", "rate limit", "too many requests", "quota", "exhausted", "capacity")):
        if context == "image":
            return "Image generation is currently rate-limited or busy. Please try again in a moment."
        return "Grak AI is experiencing high demand right now. Please try again in a moment."

    if any(k in msg for k in ("timeout", "timed out", "timeouterror", "deadline")):
        if context == "image":
            return "Image generation timed out. The server might be busy, please retry."
        return "The AI service took too long to respond. Please try again."

    if any(k in msg for k in ("content_filtered", "safety", "blocked", "content policy")):
        return "Your request could not be processed as phrased. Please try adjusting the wording."

    if any(
        k in msg
        for k in (
            "401",
            "403",
            "unauthorized",
            "authentication",
            "api_key",
            "api key",
            "not configured",
            "missing",
            "nvapi-",
            "aizasy",
            "invalid token",
            "503",
            "unavailable",
            "high demand",
            "overloaded",
        )
    ):
        if context == "image":
            return "Image generation is temporarily unavailable. Please try again later."
        if context == "voice":
            return "Voice service is temporarily unavailable. Please try again later."
        return "The AI service is temporarily unavailable. Please try again later."

    if context == "image":
        return "Image generation could not be completed right now. Please try again."
    if context == "voice":
        return "Voice assistant encountered a temporary error. Please try again."
    if context == "upload":
        return "The uploaded file could not be processed safely."
    if context == "research":
        return "The research engine is temporarily unavailable. Please try again shortly."
    return "The AI service encountered an unexpected error. Please try again."


def normalize_api_key(raw: Optional[str]) -> str:
    """
    Clean env var API key formatting and reject values containing internal
    whitespace or control characters (prevents HTTP header injection / crashes).
    """
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lstrip("=").strip().strip('"').strip("'").lstrip("=").strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return ""
    return cleaned


def strip_control_chars(value: str, allow_newlines: bool = True) -> str:
    """Remove null bytes and ASCII control characters safely."""
    if not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", value)
    if not allow_newlines:
        cleaned = cleaned.replace("\r", " ").replace("\n", " ")
    return cleaned


def is_valid_conversation_id(conv_id: Optional[str]) -> bool:
    if conv_id is None:
        return True
    s = conv_id.strip()
    return bool(s) and len(s) <= MAX_CONVERSATION_ID_LEN and bool(_SAFE_CONV_ID_RE.match(s))


def validate_safe_filename(filename: Optional[str], default_name: str = "upload.bin") -> str:
    """Strip directory traversal components and control chars from an uploaded filename."""
    if not filename or not isinstance(filename, str):
        return default_name
    cleaned = strip_control_chars(filename, allow_newlines=False).replace("\\", "/")
    base = os.path.basename(cleaned).strip().lstrip(".")
    if not base or base in (".", ".."):
        return default_name
    # Replace unsafe characters while keeping readable extension
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    if not base:
        return default_name
    if len(base) > 200:
        stem, ext = os.path.splitext(base)
        base = stem[: 200 - len(ext)] + ext
    return base


def clamp_image_dimensions(
    width: int,
    height: int,
    min_dim: int = MIN_IMAGE_DIM,
    max_dim: int = MAX_IMAGE_DIM,
) -> Tuple[int, int]:
    """Clamp requested image dimensions to safe production bounds."""
    try:
        w = int(width)
    except (TypeError, ValueError):
        w = 1024
    try:
        h = int(height)
    except (TypeError, ValueError):
        h = 1024
    return max(min_dim, min(w, max_dim)), max(min_dim, min(h, max_dim))


def _has_valid_image_magic(data: bytes) -> bool:
    """Check binary signature against supported raster image formats."""
    if len(data) < 12:
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith(b"BM"):
        return True
    return False


def decode_base64_image(
    raw_b64: str,
    max_chars: int = MAX_IMAGE_BASE64_CHARS,
    max_bytes: int = MAX_IMAGE_RAW_BYTES,
) -> Tuple[Optional[bytes], str, Optional[str]]:
    """
    Safely decode an inline data URI or raw base64 image string with strict
    size limits, MIME allowlisting, and magic-byte validation.
    Returns (decoded_bytes_or_none, mime_type, error_or_none).
    """
    if not raw_b64 or not isinstance(raw_b64, str):
        return None, "image/png", "Empty image payload"

    payload = raw_b64.strip()
    if len(payload) > max_chars:
        return None, "image/png", "Image payload exceeds maximum allowed size."

    mime = "image/png"
    if payload.lower().startswith("data:"):
        if "base64," not in payload[:128]:
            return None, "image/png", "Invalid image data URI encoding."
        prefix, payload = payload.split(",", 1)
        header_mime = prefix[5:].split(";", 1)[0].strip().lower()
        if header_mime not in ALLOWED_IMAGE_MIMES:
            return None, "image/png", "Unsupported image media type."
        mime = "image/jpeg" if header_mime == "image/jpg" else header_mime
    elif "base64," in payload[:128]:
        return None, "image/png", "Invalid image data prefix."

    # Strip internal whitespace often wrapped in base64 strings
    compact_b64 = re.sub(r"\s+", "", payload)
    if not compact_b64:
        return None, mime, "Empty base64 image content."

    # Reject non-base64 characters before decoding
    try:
        decoded = base64.b64decode(compact_b64, validate=True)
    except Exception:
        return None, mime, "Malformed base64 image payload."

    if len(decoded) == 0 or len(decoded) > max_bytes:
        return None, mime, "Decoded image exceeds allowed byte limit."

    if not _has_valid_image_magic(decoded):
        return None, mime, "Image bytes do not match a valid PNG/JPEG/WEBP/GIF/BMP file."

    return decoded, mime, None


def validate_local_image_path(image_ref: str, downloads_dir: str) -> Optional[str]:
    """
    Safely resolve `/api/images/<fname>` or `/downloads/<fname>` strictly inside `downloads_dir`.
    Returns verified real file path or None if invalid / traversal detected.
    """
    if not image_ref or not isinstance(image_ref, str):
        return None

    ref = strip_control_chars(image_ref, allow_newlines=False).strip()
    parsed = urllib.parse.urlparse(ref)
    if parsed.scheme or parsed.netloc:
        return None

    raw_path = parsed.path or ""
    # Check both raw and URL-decoded path to defeat %2e%2e / %2f / %5c tricks
    decoded_path = urllib.parse.unquote(raw_path).replace("\\", "/")

    rel_name: Optional[str] = None
    for prefix in ("/api/images/", "/downloads/"):
        if decoded_path.startswith(prefix):
            rel_name = decoded_path[len(prefix):]
            break

    if not rel_name or "/" in rel_name or "\\" in rel_name or ".." in rel_name:
        return None

    if not _SAFE_LOCAL_IMAGE_RE.match(rel_name):
        return None

    real_base = os.path.realpath(downloads_dir)
    candidate = os.path.realpath(os.path.join(real_base, rel_name))
    if not candidate.startswith(real_base + os.sep):
        return None

    if not os.path.isfile(candidate):
        return None

    try:
        size = os.path.getsize(candidate)
    except OSError:
        return None

    if size <= 0 or size > MAX_IMAGE_RAW_BYTES:
        return None

    return candidate


def _is_ip_safe_public(ip_obj: ipaddress._BaseAddress) -> bool:
    """Return True ONLY if `ip_obj` is a globally routable public IP address."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_ip_safe_public(ip_obj.ipv4_mapped)

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False

    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return False

    return bool(ip_obj.is_global)


def validate_remote_image_url(url: str, allow_http: bool = False) -> Tuple[bool, str]:
    """
    Validate an external image URL against SSRF vectors:
    - Enforces scheme (`https` only by default, or `http`/`https` if `allow_http=True`)
    - Rejects credentials in URL (`user:pass@host`)
    - Blocks localhost, internal suffixes, cloud metadata endpoints, and non-public ports
    - Resolves DNS and rejects any private/loopback/link-local/CGNAT/reserved IP
    """
    if not url or not isinstance(url, str):
        return False, "Empty URL"

    cleaned = url.strip()
    if len(cleaned) > MAX_URL_LENGTH:
        return False, "URL exceeds maximum allowed length"

    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return False, "URL contains invalid control or whitespace characters"

    try:
        parsed = urllib.parse.urlparse(cleaned)
    except Exception:
        return False, "Malformed URL"

    allowed_schemes = ("http", "https") if allow_http else ("https",)
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        return False, "Unsupported or insecure URL scheme"

    if parsed.username or parsed.password:
        return False, "Embedded URL credentials are not allowed"

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "URL host is missing"

    if parsed.port is not None and parsed.port not in (80, 443):
        return False, "Disallowed URL port"

    if host in _BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        return False, "Internal or restricted host is not allowed"

    # Direct IP literal check (works offline too)
    try:
        ip_literal = ipaddress.ip_address(host)
        if not _is_ip_safe_public(ip_literal):
            return False, "Private or restricted IP address is not allowed"
        return True, ""
    except ValueError:
        pass  # Host is a domain name; verify resolved DNS addresses below

    try:
        addr_infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False, "Target host could not be resolved safely"
    except Exception:
        return False, "Host validation failed"

    if not addr_infos:
        return False, "Target host resolved to no addresses"

    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = sockaddr[0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False, "Target host resolved to an invalid IP"
        if not _is_ip_safe_public(resolved_ip):
            return False, "Target host resolves to a restricted IP address"

    return True, ""


def is_valid_image_edit_ref(ref: str) -> Tuple[bool, str]:
    """
    Validate `edit_image_url` submitted by clients:
    Allows local `/api/images/...` or `/downloads/...` image paths,
    `data:image/...;base64,...`, or SSRF-safe `https://...` URLs.
    """
    if not ref or not isinstance(ref, str):
        return False, "Empty image reference"

    s = strip_control_chars(ref, allow_newlines=False).strip()
    if not s:
        return False, "Empty image reference"

    if s.lower().startswith("data:"):
        decoded, _, err = decode_base64_image(s)
        if err or not decoded:
            return False, err or "Invalid inline image data"
        return True, ""

    if len(s) > MAX_URL_LENGTH:
        return False, "Image reference URL is too long"

    parsed = urllib.parse.urlparse(s)
    if not parsed.scheme and not parsed.netloc:
        decoded_path = urllib.parse.unquote(parsed.path or "").replace("\\", "/")
        for prefix in ("/api/images/", "/downloads/"):
            if decoded_path.startswith(prefix):
                rel = decoded_path[len(prefix):]
                if rel and "/" not in rel and ".." not in rel and _SAFE_LOCAL_IMAGE_RE.match(rel):
                    return True, ""
        return False, "Invalid local image reference path"

    return validate_remote_image_url(s, allow_http=False)


def escape_sql_like(term: str) -> str:
    """Escape LIKE wildcards `%`, `_`, and `\\` in user search filters."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SlidingWindowRateLimiter:
    """
    Thread-safe in-memory sliding-window rate limiter with bounded bucket eviction.
    Suitable for per-user and per-IP burst/DoS protection on API & SSE endpoints.
    """

    def __init__(self, max_keys: int = 10_000):
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._max_keys = max_keys

    def check_and_hit(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        """
        Record an attempt for `key` if under `limit` within `window_seconds`.
        Returns (allowed: bool, retry_after_seconds: int).
        """
        if limit <= 0 or window_seconds <= 0:
            return True, 0

        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            if len(self._buckets) >= self._max_keys and key not in self._buckets:
                self._evict_expired(cutoff)
                if len(self._buckets) >= self._max_keys:
                    # Drop oldest bucket deterministically if saturated
                    oldest_key = next(iter(self._buckets))
                    self._buckets.pop(oldest_key, None)

            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
                return False, retry_after

            dq.append(now)
            return True, 0

    def _evict_expired(self, cutoff: float) -> None:
        stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for k in stale:
            del self._buckets[k]

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
