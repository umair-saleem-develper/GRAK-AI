import json
import logging
from sqlalchemy.orm import Session
from fastapi import Request
from models import AuthAuditLog
from services.security_utils import strip_control_chars

logger = logging.getLogger(__name__)


def log_auth_event(
    db: Session,
    event_type: str,
    status: str,
    user_id: str = None,
    ip: str = None,
    user_agent: str = None,
    metadata: dict = None,
):
    """Logs an authentication event to the audit table safely without throwing."""
    try:
        log_entry = AuthAuditLog(
            user_id=user_id,
            ip=strip_control_chars(ip or "", allow_newlines=False)[:64] or None,
            user_agent=strip_control_chars(user_agent or "", allow_newlines=False)[:300] or None,
            event_type=strip_control_chars(event_type or "", allow_newlines=False)[:100],
            status=strip_control_chars(status or "", allow_newlines=False)[:32],
            metadata_info=json.dumps(metadata)[:2000] if metadata else None,
        )
        db.add(log_entry)
        db.commit()
    except Exception:
        logger.warning("[Audit] Failed to write auth audit log", exc_info=True)
        db.rollback()


def get_client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        first_ip = forwarded_for.split(",", 1)[0].strip()
        cleaned = strip_control_chars(first_ip, allow_newlines=False)[:64]
        if cleaned:
            return cleaned
    return strip_control_chars(request.client.host, allow_newlines=False)[:64] if request.client else "unknown"


def get_user_agent(request: Request) -> str:
    return strip_control_chars(request.headers.get("User-Agent", "unknown"), allow_newlines=False)[:300]
