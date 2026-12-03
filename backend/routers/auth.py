from datetime import datetime, timedelta
import hashlib
import logging
import os
import secrets
import threading
import time
from typing import Dict, Optional, Tuple
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

import models
import schemas
from config import settings
from database import get_db
from middleware import limiter
from services import auth
from services.audit import get_client_ip, get_user_agent, log_auth_event
from services.email_service import send_otp_email
from services.firebase_service import verify_firebase_token
from services.security_utils import mask_secrets

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])

# Short-lived concurrent refresh race grace window (seconds) -> prevents multi-tab
# simultaneous refresh races from falsely invalidating valid sessions, while detecting
# late replay of rotated tokens.
_ROTATION_GRACE_SECONDS = 15.0
_RECENTLY_ROTATED_LOCK = threading.Lock()
_RECENTLY_ROTATED_RT: Dict[str, Tuple[str, float]] = {}  # old_hash -> (session_id, rotated_monotonic)


def reset_rotated_refresh_cache() -> None:
    """Clear in-memory refresh rotation cache (used in automated tests)."""
    with _RECENTLY_ROTATED_LOCK:
        _RECENTLY_ROTATED_RT.clear()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if proto:
        return proto == "https"
    if request.url.scheme == "https":
        return True
    return os.getenv("ENV", settings.ENV).lower() == "production"


def _cookie_params(request: Request) -> dict:
    raw_samesite = (getattr(settings, "COOKIE_SAMESITE", "lax") or "lax").strip().lower()
    samesite = raw_samesite if raw_samesite in ("lax", "strict", "none") else "lax"
    secure = True if samesite == "none" else _is_https_request(request)
    return {
        "httponly": True,
        "secure": secure,
        "samesite": samesite,
        "path": "/",
    }


def _set_refresh_cookie(request: Request, response: Response, raw_refresh_token: str) -> None:
    response.set_cookie(
        key="refresh_token",
        value=raw_refresh_token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
        **_cookie_params(request),
    )


def _clear_refresh_cookie(request: Request, response: Response) -> None:
    params = _cookie_params(request)
    response.delete_cookie(
        key="refresh_token",
        path=params["path"],
        secure=params["secure"],
        httponly=params["httponly"],
        samesite=params["samesite"],
    )


def _error_response_clearing_cookie(request: Request, detail: str, status_code: int = 401) -> JSONResponse:
    """Return an error JSONResponse with the Set-Cookie deletion header intact (HTTPException drops Response cookies)."""
    resp = JSONResponse(status_code=status_code, content={"detail": detail})
    _clear_refresh_cookie(request, resp)
    return resp


def _record_rotated_token(old_hash: str, session_id: str) -> None:
    now = time.monotonic()
    with _RECENTLY_ROTATED_LOCK:
        if len(_RECENTLY_ROTATED_RT) > 10_000:
            cutoff = now - 3600.0
            stale = [k for k, (_, ts) in _RECENTLY_ROTATED_RT.items() if ts < cutoff]
            for k in stale:
                del _RECENTLY_ROTATED_RT[k]
            if len(_RECENTLY_ROTATED_RT) > 10_000:
                _RECENTLY_ROTATED_RT.clear()
        _RECENTLY_ROTATED_RT[old_hash] = (session_id, now)


def _issue_session_tokens(
    db: Session,
    request: Request,
    response: Response,
    user: models.User,
    event_type: str,
    metadata: Optional[dict] = None,
) -> str:
    """Create persistent DB session, set HttpOnly refresh cookie, and return short-lived access JWT."""
    ip = get_client_ip(request)
    ua = get_user_agent(request)

    access_token = auth.create_access_token(data={"sub": user.id})
    raw_refresh_token = str(uuid.uuid4())
    hashed_refresh = hash_token(raw_refresh_token)

    session = models.Session(
        user_id=user.id,
        refresh_token_hash=hashed_refresh,
        ip_address=ip,
        user_agent=ua,
        device_name=None,
        expires_at=datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(session)
    db.commit()

    _set_refresh_cookie(request, response, raw_refresh_token)
    log_auth_event(db, event_type, "success", user.id, ip, ua, metadata)
    return access_token


@router.post("/firebase")
@limiter.limit("10/minute")
def firebase_login(
    request: Request,
    response: Response,
    body: Optional[schemas.FirebaseLoginRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    ip = get_client_ip(request)
    ua = get_user_agent(request)

    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif body and body.token:
        token = body.token.strip()

    if not token or len(token) > 4096:
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    try:
        decoded_token = verify_firebase_token(token)
        email = decoded_token.get("email")

        if not email:
            raise ValueError("Email missing from Firebase token")

        user = db.query(models.User).filter(models.User.email == email).first()

        if not user:
            random_pw = auth.get_password_hash(str(uuid.uuid4()))
            user = models.User(
                email=email,
                hashed_password=random_pw,
                is_verified=decoded_token.get("email_verified", False),
                display_name=decoded_token.get("name"),
            )
            db.add(user)
            db.commit()
            db.refresh(user)

        if user.locked_until and user.locked_until.replace(tzinfo=None) > datetime.utcnow():
            log_auth_event(
                db,
                "Failed Login",
                "failure",
                user_id=user.id,
                ip=ip,
                user_agent=ua,
                metadata={"reason": "account_locked"},
            )
            raise HTTPException(status_code=403, detail="Account locked. Try again later.")

        provider = decoded_token.get("firebase", {}).get("sign_in_provider", "firebase")
        access_token = _issue_session_tokens(
            db=db,
            request=request,
            response=response,
            user=user,
            event_type="Google Login" if provider == "google.com" else "Email Login",
            metadata={"provider": provider},
        )
        return {"success": True, "data": {"access_token": access_token}, "error": None}

    except HTTPException:
        raise
    except ValueError as e:
        log_auth_event(db, "Login", "failure", ip=ip, user_agent=ua, metadata={"error": mask_secrets(e)[:200]})
        raise HTTPException(status_code=401, detail="Invalid Firebase token")
    except Exception as e:
        logger.warning(f"[Auth] Firebase login failed: {mask_secrets(e)}", exc_info=True)
        log_auth_event(db, "Login", "failure", ip=ip, user_agent=ua, metadata={"error": "Token verification failed"})
        raise HTTPException(status_code=401, detail="Authentication failed. Please sign in again.")


@router.post("/refresh")
@limiter.limit("30/minute")
def refresh_token(request: Request, response: Response, db: Session = Depends(get_db)):
    ip = get_client_ip(request)
    ua = get_user_agent(request)
    raw_rt = request.cookies.get("refresh_token")

    if not raw_rt:
        raise HTTPException(status_code=401, detail="No refresh token found")

    hashed_rt = hash_token(raw_rt)
    session = (
        db.query(models.Session)
        .filter(
            models.Session.refresh_token_hash == hashed_rt,
            models.Session.revoked == False,
        )
        .first()
    )

    if not session:
        # Check if this token was just rotated concurrently (multi-tab race vs replay)
        rotated_entry = None
        with _RECENTLY_ROTATED_LOCK:
            rotated_entry = _RECENTLY_ROTATED_RT.get(hashed_rt)

        if rotated_entry:
            sess_id, rotated_at = rotated_entry
            age = time.monotonic() - rotated_at
            active_session = (
                db.query(models.Session)
                .filter(
                    models.Session.id == sess_id,
                    models.Session.revoked == False,
                )
                .first()
            )
            if active_session and age <= _ROTATION_GRACE_SECONDS:
                if active_session.expires_at.replace(tzinfo=None) >= datetime.utcnow():
                    user = db.query(models.User).filter(models.User.id == active_session.user_id).first()
                    if user and not (
                        user.locked_until and user.locked_until.replace(tzinfo=None) > datetime.utcnow()
                    ):
                        active_session.last_activity = datetime.utcnow()
                        active_session.expires_at = datetime.utcnow() + timedelta(
                            days=settings.REFRESH_TOKEN_EXPIRE_DAYS
                        )
                        db.commit()
                        access_token = auth.create_access_token(data={"sub": active_session.user_id})
                        log_auth_event(
                            db,
                            "Token Refresh",
                            "success",
                            active_session.user_id,
                            ip,
                            ua,
                            {"concurrent_grace": True},
                        )
                        return {"success": True, "data": {"access_token": access_token}, "error": None}
            elif active_session:
                # Late reuse of an already-rotated refresh token -> revoke session
                active_session.revoked = True
                db.commit()
                log_auth_event(
                    db,
                    "Token Reuse Detected",
                    "failure",
                    user_id=active_session.user_id,
                    ip=ip,
                    user_agent=ua,
                )

        return _error_response_clearing_cookie(request, "Invalid or expired session", 401)

    if session.expires_at.replace(tzinfo=None) < datetime.utcnow():
        session.revoked = True
        db.commit()
        return _error_response_clearing_cookie(request, "Invalid or expired session", 401)

    user = db.query(models.User).filter(models.User.id == session.user_id).first()
    if not user:
        session.revoked = True
        db.commit()
        return _error_response_clearing_cookie(request, "Invalid or expired session", 401)

    if user.locked_until and user.locked_until.replace(tzinfo=None) > datetime.utcnow():
        session.revoked = True
        db.commit()
        return _error_response_clearing_cookie(request, "Account locked. Try again later.", 403)

    # Rotate refresh token safely and slide persistent expiration window
    new_raw_rt = str(uuid.uuid4())
    new_hashed_rt = hash_token(new_raw_rt)
    _record_rotated_token(hashed_rt, session.id)

    session.refresh_token_hash = new_hashed_rt
    session.last_activity = datetime.utcnow()
    session.expires_at = datetime.utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    db.commit()

    access_token = auth.create_access_token(data={"sub": session.user_id})
    _set_refresh_cookie(request, response, new_raw_rt)

    log_auth_event(db, "Token Refresh", "success", session.user_id, ip, ua)
    return {"success": True, "data": {"access_token": access_token}, "error": None}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    ip = get_client_ip(request)
    ua = get_user_agent(request)
    raw_rt = request.cookies.get("refresh_token")

    if raw_rt:
        hashed_rt = hash_token(raw_rt)
        session = (
            db.query(models.Session)
            .filter(models.Session.refresh_token_hash == hashed_rt)
            .first()
        )
        if not session:
            with _RECENTLY_ROTATED_LOCK:
                rotated_entry = _RECENTLY_ROTATED_RT.get(hashed_rt)
            if rotated_entry:
                session = db.query(models.Session).filter(models.Session.id == rotated_entry[0]).first()
        if session:
            session.revoked = True
            log_auth_event(db, "Logout", "success", session.user_id, ip, ua)
            db.commit()

    _clear_refresh_cookie(request, response)
    return {"success": True, "data": {}, "error": None}


@router.post("/logout-all")
def logout_all(
    current_user: models.User = Depends(auth.get_current_user),
    request: Request = None,
    response: Response = None,
    db: Session = Depends(get_db),
):
    ip = get_client_ip(request) if request else "unknown"
    ua = get_user_agent(request) if request else "unknown"

    db.query(models.Session).filter(
        models.Session.user_id == current_user.id,
        models.Session.revoked == False,
    ).update({"revoked": True})
    db.commit()

    if response is not None and request is not None:
        _clear_refresh_cookie(request, response)

    log_auth_event(db, "Logout All", "success", current_user.id, ip, ua)
    return {"success": True, "data": {}, "error": None}


@router.get("/me")
def get_me(current_user: models.User = Depends(auth.get_current_user)):
    data = {
        "id": current_user.id,
        "email": current_user.email,
        "role": current_user.role,
        "is_verified": current_user.is_verified,
        "tokens": current_user.tokens,
        "display_name": current_user.display_name,
        "avatar_url": current_user.avatar_url,
    }
    return {"success": True, "data": data, "error": None}


@router.post("/send-otp")
@limiter.limit("5/hour")
def send_otp(req: schemas.SendOTPRequest, request: Request, db: Session = Depends(get_db)):
    cooldown_time = datetime.utcnow() - timedelta(seconds=30)
    recent_otp = (
        db.query(models.OTPVerification)
        .filter(
            models.OTPVerification.email == req.email,
            models.OTPVerification.purpose == req.purpose,
            models.OTPVerification.created_at > cooldown_time,
        )
        .first()
    )

    if recent_otp:
        raise HTTPException(status_code=429, detail="Please wait 30 seconds before requesting another OTP.")

    db.query(models.OTPVerification).filter(
        models.OTPVerification.email == req.email,
        models.OTPVerification.purpose == req.purpose,
    ).delete()

    otp_code = str(secrets.randbelow(900000) + 100000)
    otp_hash = hash_token(otp_code)

    new_otp = models.OTPVerification(
        email=req.email,
        otp_hash=otp_hash,
        purpose=req.purpose,
        expires_at=datetime.utcnow() + timedelta(minutes=10),
    )
    db.add(new_otp)
    db.commit()

    try:
        send_otp_email(req.email, otp_code)
    except Exception:
        db.delete(new_otp)
        db.commit()
        raise HTTPException(status_code=500, detail="Failed to send OTP email")

    return {"success": True, "message": "OTP sent successfully"}


@router.post("/verify-otp")
@limiter.limit("5/minute")
def verify_otp(
    req: schemas.VerifyOTPRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
):
    ip = get_client_ip(request)
    ua = get_user_agent(request)

    otp_record = (
        db.query(models.OTPVerification)
        .filter(
            models.OTPVerification.email == req.email,
            models.OTPVerification.purpose == req.purpose,
        )
        .first()
    )

    if not otp_record:
        raise HTTPException(status_code=400, detail="No OTP requested for this email or it has expired.")

    if otp_record.attempts >= 3:
        db.delete(otp_record)
        db.commit()
        raise HTTPException(status_code=400, detail="Too many failed attempts. Please request a new OTP.")

    if datetime.utcnow() > otp_record.expires_at.replace(tzinfo=None):
        db.delete(otp_record)
        db.commit()
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    provided_hash = hash_token(req.code.strip())
    if provided_hash != otp_record.otp_hash:
        otp_record.attempts += 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid code. Please try again.")

    otp_record.verified_at = datetime.utcnow()
    db.delete(otp_record)

    user = db.query(models.User).filter(models.User.email == req.email).first()

    if not user:
        random_pw = auth.get_password_hash(str(uuid.uuid4()))
        user = models.User(
            email=req.email,
            hashed_password=random_pw,
            is_verified=True,
            display_name=req.email.split("@")[0],
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    elif not user.is_verified:
        user.is_verified = True
        db.commit()

    if user.locked_until and user.locked_until.replace(tzinfo=None) > datetime.utcnow():
        log_auth_event(
            db,
            "Failed Login",
            "failure",
            user_id=user.id,
            ip=ip,
            user_agent=ua,
            metadata={"reason": "account_locked"},
        )
        raise HTTPException(status_code=403, detail="Account locked. Try again later.")

    access_token = _issue_session_tokens(
        db=db,
        request=request,
        response=response,
        user=user,
        event_type="Email Login",
        metadata={"method": "otp"},
    )
    return {"success": True, "data": {"access_token": access_token}, "error": None}
