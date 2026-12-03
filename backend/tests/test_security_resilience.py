"""
test_security_resilience.py
───────────────────────────
Integration and unit test suite validating backend stability, provider isolation,
input validation, SSRF/path-traversal protection, auth/CORS guards, rate limiting,
and zero secret/traceback leakage across Grak AI's chat and image pipelines.

Run with:
    ..\\..\\.venv2\\Scripts\\python.exe -m pytest tests/test_security_resilience.py -v
"""
import os
import sys
import json
import types as pytypes
import socket
import asyncio
import unittest.mock as mock
from datetime import datetime, timedelta, timezone

import pytest

# Force isolated testing environment BEFORE importing database/main
BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, BACKEND_DIR)
os.environ["ENV"] = "testing"

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models
from config import settings
from database import Base, get_db
from main import app
from middleware import api_rate_limiter
from services.auth import create_access_token, get_password_hash


# ── Isolated Test Database ────────────────────────────────────────────────────
TEST_ENGINE = create_engine(
    settings.TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    Base.metadata.drop_all(bind=TEST_ENGINE)
    Base.metadata.create_all(bind=TEST_ENGINE)
    api_rate_limiter.reset()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield
    app.dependency_overrides.clear()
    api_rate_limiter.reset()
    Base.metadata.drop_all(bind=TEST_ENGINE)


client = TestClient(app, raise_server_exceptions=False)


def _create_user_and_headers(locked: bool = False) -> tuple[str, dict]:
    db = TestingSessionLocal()
    try:
        user = models.User(
            email=f"sec_{os.urandom(4).hex()}@example.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            is_verified=True,
            locked_until=(datetime.now(timezone.utc) + timedelta(minutes=30)) if locked else None,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        token = create_access_token({"sub": user.id})
        return user.id, {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# 1. Crash Resilience & Missing / Invalid API Keys
# ─────────────────────────────────────────────────────────────────────────────

class TestProviderIsolationAndCrashResilience:
    def test_gateway_with_all_missing_keys_does_not_crash_stream(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "")
        monkeypatch.setenv("GROQ_API_KEY", "   \n  ")  # malformed whitespace key
        monkeypatch.setenv("OPENROUTER_API_KEY", "")

        from services.ai.gateway import AIGateway

        gw = AIGateway()
        assert gw.providers == []

        async def collect():
            return [chunk async for chunk in gw.stream([{"role": "user", "content": "Hello"}])]

        chunks = asyncio.run(collect())
        assert len(chunks) == 1
        assert chunks[0].is_done is True
        assert chunks[0].provider == "none"
        text = chunks[0].content
        assert "GEMINI_API_KEY" not in text
        assert "GROQ_API_KEY" not in text
        assert "api key" not in text.lower()

    def test_gateway_failover_when_primary_leaks_secret_in_error(self, monkeypatch):
        from services.ai.gateway import AIGateway
        from services.ai.providers.base import AIStreamChunk, BaseAIProvider

        class CrashingPrimary(BaseAIProvider):
            @property
            def provider_name(self):
                return "gemini"

            async def chat(self, messages, model, **kwargs):
                raise RuntimeError("401 Unauthorized for key AIzaSySecret1234567890")

            async def stream(self, messages, model, **kwargs):
                raise RuntimeError("401 Unauthorized for key AIzaSySecret1234567890")
                yield  # make async generator

            async def embeddings(self, text, model, **kwargs):
                return []

            async def image(self, prompt, model, **kwargs):
                return ""

        class WorkingFallback(BaseAIProvider):
            @property
            def provider_name(self):
                return "groq"

            async def chat(self, messages, model, **kwargs):
                raise NotImplementedError

            async def stream(self, messages, model, **kwargs):
                yield AIStreamChunk(content="Safe reply", is_done=False, model=model, provider="groq")
                yield AIStreamChunk(content="", is_done=True, model=model, provider="groq")

            async def embeddings(self, text, model, **kwargs):
                return []

            async def image(self, prompt, model, **kwargs):
                return ""

        gw = AIGateway.__new__(AIGateway)
        gw.providers = [CrashingPrimary(), WorkingFallback()]

        async def collect():
            return [c async for c in gw.stream([{"role": "user", "content": "Hi"}])]

        chunks = asyncio.run(collect())
        combined = "".join(c.content for c in chunks)
        assert "Safe reply" in combined
        assert "AIzaSy" not in combined
        assert chunks[-1].fallback is True

    def test_both_providers_fail_stream_returns_sanitized_message(self):
        from services.ai.gateway import AIGateway
        from services.ai.providers.base import BaseAIProvider

        class FailingProvider(BaseAIProvider):
            def __init__(self, name, msg):
                self._name = name
                self._msg = msg

            @property
            def provider_name(self):
                return self._name

            async def chat(self, messages, model, **kwargs):
                raise RuntimeError(self._msg)

            async def stream(self, messages, model, **kwargs):
                raise RuntimeError(self._msg)
                yield

            async def embeddings(self, text, model, **kwargs):
                return []

            async def image(self, prompt, model, **kwargs):
                return ""

        gw = AIGateway.__new__(AIGateway)
        gw.providers = [
            FailingProvider("gemini", "403 Forbidden: AIzaSyDeadKey99999 traceback"),
            FailingProvider("groq", "401 Invalid API Key: gsk_DeadSecret99999"),
        ]

        async def collect():
            return [c async for c in gw.stream([{"role": "user", "content": "Hi"}])]

        chunks = asyncio.run(collect())
        assert len(chunks) == 1
        msg = chunks[0].content
        assert "AIzaSy" not in msg
        assert "gsk_" not in msg
        assert "DeadKey" not in msg
        assert "temporarily unavailable" in msg.lower()

    def test_normal_chat_survives_broken_image_service_and_missing_keys(self, monkeypatch):
        """Even if image generation crashes during an image-intent prompt, text chat still streams cleanly."""
        _, headers = _create_user_and_headers()

        import routers.messages as msg_router
        from services.ai.providers.base import AIStreamChunk

        async def broken_image(*args, **kwargs):
            raise RuntimeError("Upstream crashed with key nvapi-LeakySecretKey12345")

        async def fake_stream(messages, apply_identity=True):
            yield AIStreamChunk(content="Here is a helpful text answer.", is_done=False, model="m", provider="groq")
            yield AIStreamChunk(content="", is_done=True, model="m", provider="groq")

        async def noop_title(*args, **kwargs):
            return None

        monkeypatch.setattr(msg_router, "generate_or_edit_image", broken_image)
        monkeypatch.setattr(msg_router.gateway, "stream", fake_stream)
        monkeypatch.setattr(msg_router, "async_generate_title_task", noop_title)

        res = client.post(
            "/api/chat/stream",
            json={"content": "generate an image of a solar panel"},
            headers=headers,
        )
        assert res.status_code == 200
        body = res.text
        assert "Here is a helpful text answer." in body
        assert "nvapi-" not in body
        assert "LeakySecretKey" not in body

    def test_create_image_mode_exception_never_leaks_secret_or_traceback(self, monkeypatch):
        _, headers = _create_user_and_headers()
        import routers.messages as msg_router

        async def crash_studio(*args, **kwargs):
            raise RuntimeError("NVIDIA_API_KEY2 invalid nvapi-TopSecretKey12345 Traceback line 99")

        async def noop_title(*args, **kwargs):
            return None

        monkeypatch.setattr(msg_router, "generate_or_edit_image", crash_studio)
        monkeypatch.setattr(msg_router, "async_generate_title_task", noop_title)

        res = client.post(
            "/api/chat/stream",
            json={"content": "sunset mountain", "mode": "create_image"},
            headers=headers,
        )
        assert res.status_code == 200
        assert "NVIDIA_API_KEY2" not in res.text
        assert "nvapi-" not in res.text
        assert "Traceback" not in res.text
        assert "[DONE]" in res.text

    def test_nvidia_malformed_json_does_not_crash_or_leak(self, monkeypatch):
        import services.nvidia_image as m

        monkeypatch.setenv("NVIDIA_API_KEY2", "nvapi-secretkey22222222")
        monkeypatch.setenv("NVIDIA_API_KEY", "")

        class BadJsonResponse:
            status_code = 200
            text = "<html>Gateway Error nvapi-secretkey22222222</html>"

            def json(self):
                raise ValueError("Expecting value: line 1 column 1")

        client_mock = mock.AsyncMock()
        client_mock.__aenter__ = mock.AsyncMock(return_value=client_mock)
        client_mock.__aexit__ = mock.AsyncMock(return_value=False)
        client_mock.post = mock.AsyncMock(return_value=BadJsonResponse())

        async def fail_poll(*args, **kwargs):
            return {"success": False, "error": "rate-limited", "url": None}

        monkeypatch.setattr(m, "_pollinations", fail_poll)

        with mock.patch("httpx.AsyncClient", return_value=client_mock):
            result = asyncio.run(m.generate_nvidia_image("a cat"))

        assert result["success"] is False
        assert "nvapi-" not in (result.get("error") or "")
        assert "NVIDIA_API_KEY2" not in (result.get("error") or "")


# ─────────────────────────────────────────────────────────────────────────────
# 2. Input Validation, SSRF, Path Traversal & Body Limits
# ─────────────────────────────────────────────────────────────────────────────

class TestSecurityValidationAndSSRF:
    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"content": "   "},
            {"content": "x" * 50_001},
            {"content": "hello", "mode": "invalid_mode"},
            {"content": "hello", "conversation_id": "../../etc/passwd"},
            {"content": "hello", "image_base64": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="},
            {"content": "hello", "image_base64": "not_valid_base64!!!"},
            {"content": "edit", "edit_image_url": "http://169.254.169.254/latest/meta-data/"},
            {"content": "edit", "edit_image_url": "http://127.0.0.1:8001/health"},
            {"content": "edit", "edit_image_url": "https://10.0.0.1/internal.png"},
            {"content": "edit", "edit_image_url": "https://[::1]/secret.png"},
            {"content": "edit", "edit_image_url": "file:///etc/passwd"},
            {"content": "edit", "edit_image_url": "javascript:alert(1)"},
            {"content": "edit", "edit_image_url": "/api/images/../../.env"},
            {"content": "edit", "edit_image_url": "/api/images/%2e%2e%2f.env"},
        ],
    )
    def test_chat_stream_rejects_malformed_and_ssrf_payloads(self, bad_payload):
        _, headers = _create_user_and_headers()
        res = client.post("/api/chat/stream", json=bad_payload, headers=headers)
        assert res.status_code == 422

    def test_load_image_for_edit_blocks_ssrf_and_redirect_to_loopback(self, monkeypatch, tmp_path):
        import services.image_studio as studio

        monkeypatch.setattr(studio, "DOWNLOADS_DIR", str(tmp_path))

        # 1. Traversal blocked even if an env/secret sits outside tmp_path
        secret_file = tmp_path.parent / "secret.png"
        secret_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        bytes_tr, _ = asyncio.run(studio.load_image_for_edit("/api/images/..%2Fsecret.png"))
        assert bytes_tr is None

        # 2. DNS resolving to private IP is rejected
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 443))],
        )
        bytes_priv, _ = asyncio.run(studio.load_image_for_edit("https://rebind.example.com/pic.png"))
        assert bytes_priv is None

        # 3. Redirect from public domain to 127.0.0.1 is blocked
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        fake_redirect = pytypes.SimpleNamespace(
            status_code=302,
            headers={"location": "http://127.0.0.1:8001/api/diagnostics"},
            content=b"",
        )
        client_mock = mock.AsyncMock()
        client_mock.__aenter__ = mock.AsyncMock(return_value=client_mock)
        client_mock.__aexit__ = mock.AsyncMock(return_value=False)
        client_mock.get = mock.AsyncMock(return_value=fake_redirect)

        with mock.patch("httpx.AsyncClient", return_value=client_mock):
            bytes_redir, _ = asyncio.run(studio.load_image_for_edit("https://example.com/pic.png"))
        assert bytes_redir is None

    def test_oversized_request_body_rejected_with_413(self):
        _, headers = _create_user_and_headers()
        big_json = json.dumps({"prompt": "a" * (300 * 1024)})
        res = client.post(
            "/api/image",
            data=big_json,
            headers={**headers, "Content-Type": "application/json"},
        )
        assert res.status_code == 413

    def test_upload_rejects_oversized_and_empty_and_sanitizes_filename(self):
        _, headers = _create_user_and_headers()

        # Empty file -> 400
        res_empty = client.post(
            "/api/uploads",
            files={"file": ("empty.txt", b"", "text/plain")},
            headers=headers,
        )
        assert res_empty.status_code == 400

        # Traversal filename sanitized cleanly
        res_ok = client.post(
            "/api/uploads",
            files={"file": ("../../etc/passwd.txt", b"hello safe text", "text/plain")},
            headers=headers,
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["filename"] == "passwd.txt"
        assert ".." not in res_ok.json()["filename"]

        # Oversized > 10 MB upload -> 413
        oversized_bytes = b"A" * (10 * 1024 * 1024 + 1024)
        res_big = client.post(
            "/api/uploads",
            files={"file": ("huge.txt", oversized_bytes, "text/plain")},
            headers=headers,
        )
        assert res_big.status_code == 413

    def test_invalid_conversation_id_rejected(self):
        _, headers = _create_user_and_headers()
        res = client.get("/api/conversations/bad$id!", headers=headers)
        assert res.status_code == 400


# ─────────────────────────────────────────────────────────────────────────────
# 3. Auth, Session Guards, Security Headers, CORS & Secret Redaction
# ─────────────────────────────────────────────────────────────────────────────

class TestAuthCorsAndErrorSanitization:
    @pytest.mark.parametrize(
        "method,path,payload",
        [
            ("POST", "/api/chat/stream", {"content": "hello"}),
            ("GET", "/api/conversations", None),
            ("GET", "/api/diagnostics", None),
            ("POST", "/api/diagnostics/refresh", None),
            ("POST", "/api/image", {"prompt": "cat"}),
            ("POST", "/api/research", {"query": "news"}),
        ],
    )
    def test_protected_routes_require_authentication(self, method, path, payload):
        res = client.request(method, path, json=payload)
        assert res.status_code == 401

    def test_locked_user_token_is_rejected(self):
        _, headers = _create_user_and_headers(locked=True)
        res = client.post("/api/chat/stream", json={"content": "hi"}, headers=headers)
        assert res.status_code == 403

    def test_firebase_login_error_never_leaks_exception_details(self, monkeypatch):
        import routers.auth as auth_router

        def broken_verify(token):
            raise RuntimeError("Internal Firebase cert failure /app/secrets/firebase.json")

        monkeypatch.setattr(auth_router, "verify_firebase_token", broken_verify)
        res = client.post("/api/auth/firebase", headers={"Authorization": "Bearer fake-token"})
        assert res.status_code == 401
        assert "firebase.json" not in res.text
        assert "Internal Firebase" not in res.text

    def test_security_headers_and_anchored_vercel_cors(self):
        good = client.options(
            "/health",
            headers={
                "Origin": "https://grak-ai-preview.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert good.headers.get("access-control-allow-origin") == "https://grak-ai-preview.vercel.app"

        # Bypass attempt 1: evil domain ending query with .vercel.app
        bad1 = client.options(
            "/health",
            headers={
                "Origin": "https://evil.com?.vercel.app",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert bad1.headers.get("access-control-allow-origin") is None

        # Bypass attempt 2: domain containing vercel.app as subdomain prefix
        bad2 = client.options(
            "/health",
            headers={
                "Origin": "https://vercel.app.attacker.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert bad2.headers.get("access-control-allow-origin") is None

        health = client.get("/health")
        assert health.status_code == 200
        assert health.headers.get("X-Content-Type-Options") == "nosniff"
        assert health.headers.get("X-Frame-Options") == "DENY"

    def test_mask_secrets_scrubs_provider_keys(self):
        from services.security_utils import mask_secrets

        raw = "Failed calling with Bearer nvapi-abcd1234efgh5678 and AIzaSyXYZ12345678 and gsk_secret99999"
        masked = mask_secrets(raw)
        assert "abcd1234efgh5678" not in masked
        assert "AIzaSyXYZ" not in masked
        assert "secret99999" not in masked

    def test_unhandled_server_error_returns_clean_500_without_traceback(self, monkeypatch):
        _, headers = _create_user_and_headers()
        import main as app_main

        def boom(q):
            raise RuntimeError("SECRET_DB_DSN=postgres://admin:pass@internal:5432/prod")

        monkeypatch.setattr(app_main, "hybrid_web_research", boom)
        res = client.post("/api/research", json={"query": "test query"}, headers=headers)
        assert res.status_code == 500
        assert "SECRET_DB_DSN" not in res.text
        assert "postgres://" not in res.text
        assert "Traceback" not in res.text


# ─────────────────────────────────────────────────────────────────────────────
# 4. Rate Limiting & Abuse Protection
# ─────────────────────────────────────────────────────────────────────────────

class TestRateLimiting:
    def test_chat_and_image_rate_limits_return_429(self, monkeypatch):
        _, headers = _create_user_and_headers()
        import routers.messages as msg_router
        from services.ai.providers.base import AIStreamChunk

        monkeypatch.setattr(settings, "CHAT_RATE_LIMIT_PER_MIN", 5)
        monkeypatch.setattr(settings, "IMAGE_RATE_LIMIT_PER_MIN", 2)

        async def fast_stream(messages, apply_identity=True):
            yield AIStreamChunk(content="ok", is_done=True, model="m", provider="groq")

        async def fast_img(*args, **kwargs):
            return {"success": True, "url": "/api/images/ok.png", "prompt": "p", "provider": "nvidia", "model": "m", "fallback": False, "edited": False}

        async def noop_title(*args, **kwargs):
            return None

        monkeypatch.setattr(msg_router.gateway, "stream", fast_stream)
        monkeypatch.setattr(msg_router, "generate_or_edit_image", fast_img)
        monkeypatch.setattr(msg_router, "async_generate_title_task", noop_title)

        # First 2 image requests pass (uses 2 image_user + 2 chat_user), 3rd hits IMAGE_RATE_LIMIT_PER_MIN=2
        for _ in range(2):
            r = client.post("/api/chat/stream", json={"content": "sunset", "mode": "create_image"}, headers=headers)
            assert r.status_code == 200

        r_img_limit = client.post("/api/chat/stream", json={"content": "sunset", "mode": "create_image"}, headers=headers)
        assert r_img_limit.status_code == 429
        assert "Retry-After" in r_img_limit.headers

        # Remaining 3 regular chat requests pass (total 5 hits on chat_user), 6th hits CHAT_RATE_LIMIT_PER_MIN=5
        for _ in range(3):
            r = client.post("/api/chat/stream", json={"content": "hello"}, headers=headers)
            assert r.status_code == 200

        r_chat_limit = client.post("/api/chat/stream", json={"content": "hello again"}, headers=headers)
        assert r_chat_limit.status_code == 429
        assert "Too many requests" in r_chat_limit.json()["detail"]

        # Verify upload and diagnostics endpoints enforce rate limits as well
        for _ in range(15):
            r_up = client.post(
                "/api/uploads",
                files={"file": ("doc.txt", b"hello", "text/plain")},
                headers=headers,
            )
            assert r_up.status_code == 200
        r_up_limit = client.post(
            "/api/uploads",
            files={"file": ("doc.txt", b"hello", "text/plain")},
            headers=headers,
        )
        assert r_up_limit.status_code == 429
