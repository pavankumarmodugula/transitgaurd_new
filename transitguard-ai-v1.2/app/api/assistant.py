from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import AssistantMessage, User
from ..security import rate_limiter, require_roles
from ..services import assistant
from ..services.ai import active_provider
from ..services.audit import audit
from ..services.settings_store import get_setting

router = APIRouter(prefix="/api/assistant", tags=["assistant"])
driver_only = require_roles("driver")


class AskIn(BaseModel):
    message: str = Field(min_length=1, max_length=assistant.MAX_QUESTION)


def ensure_enabled(db: Session) -> None:
    if not get_setting(db, "assistant").get("enabled", True):
        raise HTTPException(403, "The AI assistant has been disabled by your administrator.")


@router.get("/status")
def status(db: Session = Depends(get_db), user: User = Depends(driver_only)):
    p = active_provider()
    return {"enabled": get_setting(db, "assistant").get("enabled", True), "mode": "ai" if p != "rules" else "offline", "provider": p}


@router.get("/history")
def get_history(db: Session = Depends(get_db), user: User = Depends(driver_only)):
    return [assistant.message_dict(m) for m in assistant.history(db, user)]


@router.post("/ask")
def ask(data: AskIn, request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    ensure_enabled(db)
    rate_limiter.hit(f"assistant:{user.id}", 20)
    try:
        reply = assistant.ask(db, user, data.message)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    audit(db, "assistant.ask", user.id, "assistant", reply.id,
          {"provider": reply.provider, "emergency": reply.is_emergency, "filtered": reply.safety_filtered, "chars": len(data.message)},
          request, commit=True)
    return assistant.message_dict(reply)


@router.delete("/history")
def clear_history(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    db.execute(delete(AssistantMessage).where(AssistantMessage.user_id == user.id))
    audit(db, "assistant.clear", user.id, "assistant", None, None, request)
    db.commit()
    return {"ok": True}
