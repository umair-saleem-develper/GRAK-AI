"""Tests for text LLM gateway failover, diagnostics, key normalization, and ai_engine recovery."""

import asyncio
import logging
import os
import sys
import uuid

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)
os.environ["ENV"] = "testing"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import models  # noqa: E402
from config import settings  # noqa: E402
from database import Base, get_db  # noqa: E402
from main import app  # noqa: E402
from middleware import api_rate_limiter  # noqa: E402
from services.ai.gateway import AIGateway  # noqa: E402
from services.ai.providers.base import AIResponse, AIStreamChunk, BaseAIProvider  # noqa: E402
from services.ai_engine import (  # noqa: E402
    PROVIDER_DIAGNOSTICS,
    detect_gemini_credential_type,
    get_provider_config_snapshot,
    get_startup_provider_summary,
)
from services.auth import create_access_token, get_password_hash  # noqa: E402
from services.security_utils import format_text_llm_fail_log, mask_secrets, normalize_api_key  # noqa: E402


TEST_ENGINE = create_engine(
    settings.TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def reset_state():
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


class _StatusError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class _FakeProvider(BaseAIProvider):
    def __init__(self, name: str, stream_fn=None, chat_fn=None):
        self._name = name
        self._stream_fn = stream_fn
        self._chat_fn = chat_fn

    @property
    def provider_name(self) -> str:
        return self._name

    async def chat(self, messages, model, **kwargs):
        if self._chat_fn is None:
            raise NotImplementedError
        return await self._chat_fn(messages, model, **kwargs)

    async def stream(self, messages, model, **kwargs):
        if self._stream_fn is None:
            raise NotImplementedError
        async for chunk in self._stream_fn(messages, model, **kwargs):
            yield chunk

    async def embeddings(self, text, model, **kwargs):
        return []

    async def image(self, prompt, model, **kwargs):
        return ""


def _create_user_and_headers():
    db = TestingSessionLocal()
    try:
        user = models.User(
            email=f"diag_{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPassword123!"),
            is_verified=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        token = create_access_token({"sub": user.id})
        return user.id, {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


class TestTextFailover:
    def test_gateway_registers_gemini_groq_and_openrouter(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.Ab8ValidTestKey123456")
        monkeypatch.setenv("GROQ_API_KEY", "gsk_ValidTestKey123456")
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-ValidTestKey123456")

        gw = AIGateway()
        names = [p.provider_name for p in gw.providers]
        assert names == ["gemini", "groq", "openrouter"]

    @pytest.mark.parametrize(
        "failure_kind,expected_status",
        [
            ("auth_401", "401"),
            ("not_found_404", "404"),
            ("rate_limit_429", "429"),
            ("empty_stream", "none"),
        ],
    )
    def test_primary_failures_failover_cleanly_to_groq_and_openrouter(
        self, caplog, failure_kind, expected_status
    ):
        async def failing_gemini_stream(messages, model, **kwargs):
            if failure_kind == "auth_401":
                raise _StatusError("401 Unauthorized AQ.Ab8SecretShouldNeverLeak999", 401)
            if failure_kind == "not_found_404":
                raise _StatusError("404 NOT_FOUND model missing", 404)
            if failure_kind == "rate_limit_429":
                raise _StatusError("429 Quota exceeded", 429)
            if failure_kind == "empty_stream":
                yield AIStreamChunk(content="", is_done=False, model=model, provider="gemini")
                yield AIStreamChunk(content="", is_done=True, model=model, provider="gemini")

        async def failing_groq_stream(messages, model, **kwargs):
            raise _StatusError("401 Invalid API Key gsk_ShouldNeverLeak999", 401)
            yield  # pragma: no cover

        async def working_openrouter_stream(messages, model, **kwargs):
            yield AIStreamChunk(content="Hello from OpenRouter!", is_done=False, model=model, provider="openrouter")
            yield AIStreamChunk(content="", is_done=True, model=model, provider="openrouter")

        gw = AIGateway.__new__(AIGateway)
        gw.providers = [
            _FakeProvider("gemini", stream_fn=failing_gemini_stream),
            _FakeProvider("groq", stream_fn=failing_groq_stream),
            _FakeProvider("openrouter", stream_fn=working_openrouter_stream),
        ]

        caplog.set_level(logging.WARNING)

        async def collect():
            return [c async for c in gw.stream([{"role": "user", "content": "hi"}])]

        chunks = asyncio.run(collect())
        combined = "".join(c.content for c in chunks)
        assert combined == "Hello from OpenRouter!"
        assert chunks[-1].is_done is True
        assert chunks[-1].provider == "openrouter"
        assert chunks[-1].fallback is True

        fail_logs = [rec.message for rec in caplog.records if "[TEXT_LLM_FAIL]" in rec.message]
        assert any("provider=gemini" in m and f"status={expected_status}" in m for m in fail_logs)
        assert any("provider=groq" in m and "status=401" in m for m in fail_logs)
        joined_logs = "\n".join(fail_logs)
        assert "AQ.Ab8SecretShouldNeverLeak999" not in joined_logs
        assert "gsk_ShouldNeverLeak999" not in joined_logs

    def test_stream_falls_back_to_non_streaming_chat(self):
        async def broken_stream(messages, model, **kwargs):
            raise RuntimeError("502 Bad Gateway stream failed")
            yield  # pragma: no cover

        async def working_chat(messages, model, **kwargs):
            return AIResponse(
                content="Recovered via non-streaming chat!",
                model=model,
                provider="openrouter",
                total_tokens=12,
            )

        gw = AIGateway.__new__(AIGateway)
        gw.providers = [
            _FakeProvider("gemini", stream_fn=broken_stream),
            _FakeProvider("openrouter", stream_fn=broken_stream, chat_fn=working_chat),
        ]

        async def collect():
            return [c async for c in gw.stream([{"role": "user", "content": "hi"}])]

        chunks = asyncio.run(collect())
        assert "".join(c.content for c in chunks) == "Recovered via non-streaming chat!"
        assert chunks[-1].is_done is True
        assert chunks[-1].provider == "openrouter"
        assert chunks[-1].fallback is True

    def test_sse_stream_falls_back_to_ai_engine_when_gateway_returns_none(self, monkeypatch):
        _, headers = _create_user_and_headers()
        import routers.messages as msg_router

        async def gateway_total_fail(messages, apply_identity=True):
            yield AIStreamChunk(
                content="The AI service is temporarily unavailable. Please try again later.",
                is_done=True,
                model="error",
                provider="none",
            )

        async def noop_title(*args, **kwargs):
            return None

        monkeypatch.setattr(msg_router.gateway, "stream", gateway_total_fail)
        monkeypatch.setattr(msg_router, "try_generate_text", lambda msgs: "Hi! Recovered from ai_engine fallback.")
        monkeypatch.setattr(msg_router, "async_generate_title_task", noop_title)

        res = client.post(
            "/api/chat/stream",
            json={"content": "hi"},
            headers=headers,
        )
        assert res.status_code == 200
        assert "Recovered from ai_engine fallback." in res.text
        assert "temporarily unavailable" not in res.text


class TestKeysAndDiagnostics:
    def test_key_normalization_and_masking(self):
        assert normalize_api_key('  ="AIzaSyValidKey123456"  ') == "AIzaSyValidKey123456"
        assert normalize_api_key("  AQ.Ab8ValidExpressKey12345  ") == "AQ.Ab8ValidExpressKey12345"
        assert normalize_api_key("gsk_ValidGroqKey12345") == "gsk_ValidGroqKey12345"
        assert normalize_api_key("sk-or-v1-ValidOrKey12345") == "sk-or-v1-ValidOrKey12345"
        assert normalize_api_key("nvapi-ValidNvidiaKey12345") == "nvapi-ValidNvidiaKey12345"
        assert normalize_api_key("   \n\t ") == ""
        assert normalize_api_key("invalid key with space") == ""

        assert detect_gemini_credential_type("AQ.Ab8ValidExpressKey12345") == "Standard API Key"
        assert detect_gemini_credential_type("AIzaSyValidKey123456") == "Standard API Key"

        scrubbed = mask_secrets("Failure using AQ.Ab8TopSecretKey12345 and gsk_TopSecret12345")
        assert "AQ.Ab8TopSecretKey12345" not in scrubbed
        assert "gsk_TopSecret12345" not in scrubbed

        line = format_text_llm_fail_log("gemini", "gemini-3.1-flash-lite", RuntimeError("401 AQ.Ab8Leak999"))
        assert "[TEXT_LLM_FAIL]" in line
        assert "provider=gemini" in line
        assert "status=401" in line
        assert "AQ.Ab8Leak999" not in line

    def test_startup_summary_and_diagnostics_endpoint(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.Ab8SecretKey111111111")
        monkeypatch.setenv("GROQ_API_KEY", "")
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-SecretKey222222222")
        monkeypatch.setenv("NVIDIA_API_KEY2", "nvapi-SecretKey333333333")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-3.1-flash-lite")

        summary = get_startup_provider_summary()
        assert "gemini=True" in summary
        assert "groq=False" in summary
        assert "openrouter=True" in summary
        assert "nvidia=True" in summary
        assert "gemini=gemini-3.1-flash-lite" in summary
        assert "SecretKey" not in summary

        snap = get_provider_config_snapshot()
        assert snap["Gemini"]["key_configured"] is True
        assert snap["Groq"]["key_configured"] is False
        assert snap["OpenRouter"]["key_configured"] is True
        assert snap["NVIDIA"]["key_configured"] is True

        monkeypatch.setitem(PROVIDER_DIAGNOSTICS["Groq"], "probe_error", "HTTP 401: invalid_api_key")
        _, headers = _create_user_and_headers()
        res = client.get("/api/diagnostics", headers=headers)
        assert res.status_code == 200
        data = res.json()
        assert data["Gemini"]["key_configured"] is True
        assert data["Gemini"]["model"] == "gemini-3.1-flash-lite"
        assert data["Groq"]["key_configured"] is False
        assert data["Groq"]["probe_error"] == "HTTP 401: invalid_api_key"
        assert data["OpenRouter"]["key_configured"] is True
        assert data["NVIDIA"]["key_configured"] is True
