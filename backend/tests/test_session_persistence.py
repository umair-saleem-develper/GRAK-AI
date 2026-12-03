"""
test_session_persistence.py
───────────────────────────
Integration tests for persistent 30-day sessions, short-lived access JWTs,
HttpOnly/SameSite/Secure refresh cookies, safe token rotation, multi-tab race
grace & replay revocation, and explicit logout revocation.
"""
import os
import sys
import hashlib
import time as pytime
from datetime import datetime, timedelta, timezone

import pytest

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
from middleware import limiter, api_rate_limiter
import routers.auth as auth_router
from services.auth import create_access_token, get_password_hash


TEST_ENGINE = create_engine(
    settings.TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def setup_clean_db():
    Base.metadata.drop_all(bind=TEST_ENGINE)
    Base.metadata.create_all(bind=TEST_ENGINE)
    api_rate_limiter.reset()
    limiter.reset()
    auth_router.reset_rotated_refresh_cache()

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
    limiter.reset()
    auth_router.reset_rotated_refresh_cache()
    Base.metadata.drop_all(bind=TEST_ENGINE)


def _seed_user_otp_and_login(email="persist@example.com", https=True):
    db = TestingSessionLocal()
    try:
        otp_code = "654321"
        otp_hash = hashlib.sha256(otp_code.encode("utf-8")).hexdigest()
        db.add(
            models.OTPVerification(
                email=email,
                otp_hash=otp_hash,
                purpose="login",
                expires_at=datetime.utcnow() + timedelta(minutes=10),
            )
        )
        db.commit()
    finally:
        db.close()

    c = TestClient(app, base_url="https://testserver" if https else "http://testserver")
    headers = {"X-Forwarded-Proto": "https"} if https else {}
    res = c.post(
        "/api/auth/verify-otp",
        json={"email": email, "code": otp_code, "purpose": "login"},
        headers=headers,
    )
    assert res.status_code == 200
    return c, res


class TestPersistentSessionsAndRefresh:
    def test_otp_login_issues_30_day_httponly_cookie_and_short_access_token(self):
        assert settings.ACCESS_TOKEN_EXPIRE_MINUTES == 30
        assert settings.REFRESH_TOKEN_EXPIRE_DAYS == 30

        c, res = _seed_user_otp_and_login(https=True)
        access_token = res.json()["data"]["access_token"]
        assert access_token
        assert "refresh_token" not in res.json()["data"]  # Never exposed in JSON body

        set_cookie = res.headers.get("set-cookie", "").lower()
        assert "refresh_token=" in set_cookie
        assert "httponly" in set_cookie
        assert "secure" in set_cookie
        assert "samesite=lax" in set_cookie

        db = TestingSessionLocal()
        try:
            sess = db.query(models.Session).first()
            assert sess is not None
            assert sess.revoked is False
            days_left = (sess.expires_at.replace(tzinfo=None) - datetime.utcnow()).days
            assert 29 <= days_left <= 30
        finally:
            db.close()

        # Verify access token authenticates /api/auth/me
        me = c.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me.status_code == 200
        assert me.json()["data"]["email"] == "persist@example.com"

    def test_expired_access_token_refreshes_silently_and_rotates_refresh_token(self):
        c, res = _seed_user_otp_and_login(https=True)
        initial_rt = c.cookies.get("refresh_token")
        assert initial_rt

        db = TestingSessionLocal()
        try:
            user = db.query(models.User).first()
            expired_at = create_access_token(
                {"sub": user.id}, expires_delta=timedelta(minutes=-10)
            )
            # Simulate returning 20 days later
            sess = db.query(models.Session).first()
            sess.expires_at = datetime.utcnow() + timedelta(days=10)
            db.commit()
        finally:
            db.close()

        # Expired access token rejected on /me
        me_expired = c.get("/api/auth/me", headers={"Authorization": f"Bearer {expired_at}"})
        assert me_expired.status_code == 401

        # Silent refresh using persistent HttpOnly cookie succeeds & slides expiration back to 30 days
        refresh_res = c.post("/api/auth/refresh", headers={"X-Forwarded-Proto": "https"})
        assert refresh_res.status_code == 200
        new_at = refresh_res.json()["data"]["access_token"]
        assert new_at and new_at != expired_at

        rotated_rt = c.cookies.get("refresh_token")
        assert rotated_rt and rotated_rt != initial_rt

        # Sliding persistence extended expires_at back near 30 days
        db = TestingSessionLocal()
        try:
            sess = db.query(models.Session).first()
            days_left = (sess.expires_at.replace(tzinfo=None) - datetime.utcnow()).days
            assert days_left >= 29
        finally:
            db.close()

        # New access token works immediately
        me_ok = c.get("/api/auth/me", headers={"Authorization": f"Bearer {new_at}"})
        assert me_ok.status_code == 200

    def test_concurrent_grace_allows_race_but_late_replay_revokes_session(self, monkeypatch):
        c, _ = _seed_user_otp_and_login(https=True)
        rt_v1 = c.cookies.get("refresh_token")

        # Refresh #1 rotates rt_v1 -> rt_v2
        r1 = c.post("/api/auth/refresh")
        assert r1.status_code == 200
        rt_v2 = c.cookies.get("refresh_token")
        assert rt_v2 != rt_v1

        # Concurrent tab race within 15s grace window using rt_v1 still succeeds cleanly
        c_race = TestClient(app, base_url="https://testserver")
        c_race.cookies.set("refresh_token", rt_v1)
        r_race = c_race.post("/api/auth/refresh")
        assert r_race.status_code == 200
        assert r_race.json()["data"]["access_token"]

        # Simulate late replay (> 15s later) with stale rt_v1 -> revokes session!
        real_monotonic = pytime.monotonic
        monkeypatch.setattr(auth_router.time, "monotonic", lambda: real_monotonic() + 30.0)
        r_replay = c_race.post("/api/auth/refresh")
        assert r_replay.status_code == 401

        # Even rt_v2 is now revoked because replay compromised the session
        r_after_revoke = c.post("/api/auth/refresh")
        assert r_after_revoke.status_code == 401

    def test_expired_refresh_token_returns_401_and_clears_cookie(self):
        c, _ = _seed_user_otp_and_login(https=True)
        db = TestingSessionLocal()
        try:
            sess = db.query(models.Session).first()
            sess.expires_at = datetime.utcnow() - timedelta(minutes=1)
            db.commit()
        finally:
            db.close()

        res = c.post("/api/auth/refresh")
        assert res.status_code == 401
        assert "refresh_token=\"\"" in res.headers.get("set-cookie", "").lower() or "max-age=0" in res.headers.get("set-cookie", "").lower()

    def test_logout_and_logout_all_revoke_sessions(self):
        c1, res1 = _seed_user_otp_and_login(email="multi@example.com", https=True)
        rt1 = c1.cookies.get("refresh_token")
        assert rt1

        out = c1.post("/api/auth/logout")
        assert out.status_code == 200

        # Old refresh token cannot refresh anymore
        c1.cookies.set("refresh_token", rt1)
        assert c1.post("/api/auth/refresh").status_code == 401

        # Seed second & third session and verify /logout-all revokes all
        c2, res2 = _seed_user_otp_and_login(email="multi@example.com", https=True)
        at2 = res2.json()["data"]["access_token"]
        out_all = c2.post("/api/auth/logout-all", headers={"Authorization": f"Bearer {at2}"})
        assert out_all.status_code == 200
        assert c2.post("/api/auth/refresh").status_code == 401
