from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from sqlalchemy import desc

from database import get_db
from middleware import enforce_rate_limit
from models import User, Conversation, Message
from services.auth import get_current_user
from services.security_utils import (
    MAX_SEARCH_QUERY_LEN,
    MAX_TITLE_LEN,
    escape_sql_like,
    is_valid_conversation_id,
    strip_control_chars,
)

router = APIRouter(prefix="/api/conversations", tags=["Conversations"])


class ConversationUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=MAX_TITLE_LEN)
    is_pinned: Optional[bool] = None

    @field_validator("title")
    @classmethod
    def sanitize_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = strip_control_chars(v, allow_newlines=False).strip()
        if not cleaned:
            raise ValueError("Conversation title cannot be empty.")
        return cleaned[:MAX_TITLE_LEN]


def _require_valid_conv_id(conversation_id: str) -> str:
    if not is_valid_conversation_id(conversation_id):
        raise HTTPException(status_code=400, detail="Invalid conversation identifier")
    return conversation_id.strip()


@router.get("")
def list_conversations(
    request: Request,
    page: int = Query(1, ge=1, le=1000),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(default=None, max_length=MAX_SEARCH_QUERY_LEN),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    enforce_rate_limit("conv_read", current_user.id, 60, 60)

    query = db.query(Conversation).filter(
        Conversation.user_id == current_user.id,
        Conversation.deleted_at == None,
    )

    if search and search.strip():
        clean_search = escape_sql_like(strip_control_chars(search, allow_newlines=False).strip())
        query = query.filter(Conversation.title.ilike(f"%{clean_search}%", escape="\\"))

    total = query.count()

    conversations = (
        query.order_by(desc(Conversation.is_pinned), desc(Conversation.updated_at))
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    return {
        "items": [
            {
                "id": c.id,
                "title": c.title,
                "is_pinned": c.is_pinned,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
            for c in conversations
        ],
        "total": total,
        "page": page,
        "limit": limit,
    }


@router.get("/{conversation_id}")
def get_conversation(
    conversation_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    enforce_rate_limit("conv_read", current_user.id, 60, 60)
    conv_id = _require_valid_conv_id(conversation_id)

    conv = (
        db.query(Conversation)
        .filter(
            Conversation.id == conv_id,
            Conversation.user_id == current_user.id,
            Conversation.deleted_at == None,
        )
        .first()
    )

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    messages = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at)
        .all()
    )

    return {
        "id": conv.id,
        "title": conv.title,
        "is_pinned": conv.is_pinned,
        "created_at": conv.created_at.isoformat() if conv.created_at else None,
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "provider": m.provider,
                "model": m.model,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in messages
        ],
    }


@router.patch("/{conversation_id}")
def update_conversation(
    conversation_id: str,
    update_data: ConversationUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    enforce_rate_limit("conv_write", current_user.id, 30, 60)
    conv_id = _require_valid_conv_id(conversation_id)

    conv = (
        db.query(Conversation)
        .filter(
            Conversation.id == conv_id,
            Conversation.user_id == current_user.id,
            Conversation.deleted_at == None,
        )
        .first()
    )

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    if update_data.title is not None:
        conv.title = update_data.title
    if update_data.is_pinned is not None:
        conv.is_pinned = update_data.is_pinned

    db.commit()
    db.refresh(conv)

    return {"id": conv.id, "title": conv.title, "is_pinned": conv.is_pinned}


@router.delete("/{conversation_id}")
def delete_conversation(
    conversation_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    enforce_rate_limit("conv_write", current_user.id, 30, 60)
    conv_id = _require_valid_conv_id(conversation_id)

    conv = (
        db.query(Conversation)
        .filter(
            Conversation.id == conv_id,
            Conversation.user_id == current_user.id,
            Conversation.deleted_at == None,
        )
        .first()
    )

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    conv.deleted_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "success"}
