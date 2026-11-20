"""Shared helpers for server-rendered pages."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from ..config import get_settings
from ..database import SessionLocal
from ..models import Notification, User
from ..security import CSRF_COOKIE, ensure_csrf_token

settings = get_settings()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
UK = ZoneInfo("Europe/London")
FLASH_COOKIE = "tg_flash"

SEV_CLASS = {"critical": "sev-critical", "high": "sev-high", "medium": "sev-medium", "low": "sev-low"}
STATUS_CLASS = {"open": "st-open", "acknowledged": "st-ack", "assigned": "st-assigned", "in_progress": "st-progress",
                "resolved": "st-resolved", "closed": "st-closed"}


def fmt_dt(value, fmt: str = "%d %b %Y %H:%M") -> str:
    if not value:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(UK).strftime(fmt)


def ago(value) -> str:
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    s = int((datetime.now(timezone.utc) - value).total_seconds())
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


templates.env.filters["dt"] = fmt_dt
templates.env.filters["ago"] = ago
templates.env.filters["label"] = lambda s: (s or "").replace("_", " ").capitalize()
templates.env.globals["SEV_CLASS"] = SEV_CLASS
templates.env.globals["STATUS_CLASS"] = STATUS_CLASS
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["app_version"] = settings.app_version


def _unread(user: User | None) -> int:
    if not user:
        return 0
    db = SessionLocal()
    try:
        return db.scalar(select(func.count(Notification.id)).where(Notification.user_id == user.id, Notification.read_at.is_(None))) or 0
    finally:
        db.close()


def _shares_location(user: User | None) -> bool:
    """Drivers with location consent who are on shift share their position (for SOS 'nearest colleague')."""
    if not user or user.role != "driver" or not user.location_consent:
        return False
    from ..models import Driver, Shift
    db = SessionLocal()
    try:
        return db.scalar(select(Shift.id).join(Driver, Driver.id == Shift.driver_id)
                         .where(Driver.user_id == user.id, Shift.ended_at.is_(None))) is not None
    finally:
        db.close()


def render(request: Request, template: str, status_code: int = 200, **ctx) -> HTMLResponse:
    user = getattr(request.state, "user", None)
    csrf = ensure_csrf_token(request)
    flash = None
    raw = request.cookies.get(FLASH_COOKIE)
    if raw:
        try:
            flash = json.loads(unquote(raw))
        except ValueError:
            flash = None
    share = _shares_location(user)
    resp = templates.TemplateResponse(request, template, {"user": user, "csrf_token": csrf, "flash": flash,
                                                          "unread_count": _unread(user), "path": request.url.path,
                                                          "share_location": share, "ping_seconds": settings.location_ping_seconds, **ctx},
                                      status_code=status_code)
    set_csrf_cookie(resp, csrf)
    if raw:
        resp.delete_cookie(FLASH_COOKIE)
    return resp


def set_csrf_cookie(resp, token: str) -> None:
    resp.set_cookie(CSRF_COOKIE, token, httponly=True, samesite="strict", secure=settings.environment == "production", max_age=86400)


def redirect(url: str, message: str | None = None, kind: str = "success") -> RedirectResponse:
    resp = RedirectResponse(url, status_code=303)
    if message:
        resp.set_cookie(FLASH_COOKIE, quote(json.dumps({"kind": kind, "message": message})), max_age=60, httponly=True, samesite="lax")
    return resp


def render_error(request: Request, code: int, message: str) -> HTMLResponse:
    return render(request, "error.html", status_code=code, code=code, message=message)


def home_for(user: User) -> str:
    return {"driver": "/driver", "control": "/control", "admin": "/admin"}.get(user.role, "/login")


def form_float(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None
