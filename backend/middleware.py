import json
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from config import settings
from services.security_utils import SlidingWindowRateLimiter, strip_control_chars

limiter = Limiter(key_func=get_remote_address)
api_rate_limiter = SlidingWindowRateLimiter()


def get_client_ip_safe(request: Request) -> str:
    """Safely extract client IP string for rate limiting without accepting spoofed newlines/garbage."""
    if request.client and request.client.host:
        return strip_control_chars(str(request.client.host), allow_newlines=False)[:64]
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        first_ip = forwarded_for.split(",", 1)[0].strip()
        return strip_control_chars(first_ip, allow_newlines=False)[:64] or "unknown"
    return "unknown"


def enforce_rate_limit(bucket: str, identifier: str, limit: int, window_seconds: int = 60) -> None:
    """Enforce sliding-window rate limit for authenticated users or IPs; raises HTTP 429 cleanly."""
    key = f"{bucket}:{identifier}"
    allowed, retry_after = api_rate_limiter.check_and_hit(key, limit=limit, window_seconds=window_seconds)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down and try again shortly.",
            headers={"Retry-After": str(retry_after)},
        )


async def clean_rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Return consistent JSON 429 response without leaking slowapi rule internals."""
    return JSONResponse(
        status_code=429,
        content={
            "success": False,
            "detail": "Too many requests. Please slow down and try again shortly.",
            "error": "rate_limit_exceeded",
        },
        headers={"Retry-After": "60"},
    )


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """
    Pure ASGI request body size guard (no SSE buffering side effects).
    Blocks both oversized Content-Length headers and chunked request body bombs.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    def _limit_for_path(self, path: str) -> int:
        if path.startswith("/api/uploads"):
            return 12 * 1024 * 1024
        if path.startswith("/api/chat/stream"):
            return getattr(settings, "MAX_REQUEST_BODY_BYTES", 16 * 1024 * 1024)
        if path.startswith(("/api/auth/", "/api/conversations", "/api/image", "/api/document", "/api/research")):
            return 256 * 1024
        return getattr(settings, "MAX_REQUEST_BODY_BYTES", 16 * 1024 * 1024)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        max_bytes = self._limit_for_path(path)

        # 1. Fast reject via Content-Length header
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        raw_len = headers.get(b"content-length")
        if raw_len is not None:
            try:
                content_len = int(raw_len.decode("ascii"))
                if content_len > max_bytes:
                    resp = JSONResponse(
                        status_code=413,
                        content={
                            "success": False,
                            "detail": "Request payload is too large.",
                            "error": "payload_too_large",
                        },
                    )
                    await resp(scope, receive, send)
                    return
            except ValueError:
                resp = JSONResponse(
                    status_code=400,
                    content={"success": False, "detail": "Invalid Content-Length header."},
                )
                await resp(scope, receive, send)
                return

        # 2. Enforce running byte total even on chunked transfers
        bytes_received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message["type"] == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > max_bytes:
                    raise _BodyTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                resp = JSONResponse(
                    status_code=413,
                    content={
                        "success": False,
                        "detail": "Request payload is too large.",
                        "error": "payload_too_large",
                    },
                )
                await resp(scope, receive, send)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=()"
        response.headers["Content-Security-Policy"] = "default-src 'self' 'unsafe-inline' 'unsafe-eval' https: http:"
        return response


def setup_middlewares(app):
    app.state.limiter = limiter
    app.state.api_rate_limiter = api_rate_limiter
    app.add_exception_handler(RateLimitExceeded, clean_rate_limit_handler)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
