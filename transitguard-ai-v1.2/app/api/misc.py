"""Weather, notifications, analytics, simulation and WebSocket endpoints."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..database import SessionLocal, get_db
from ..models import SEVERITIES, Driver, Notification, Route, Shift, User
from ..security import COOKIE_NAME, get_current_user, require_roles, user_from_token
from ..services import analytics, simulation, weather
from ..services.audit import audit
from ..services.incidents import current_shift
from ..services.notify import notification_dict, notify_users
from ..ws import manager

router = APIRouter(prefix="/api", tags=["weather", "notifications", "analytics"])


# ------------------------------ weather
def alert_dict(a) -> dict:
    return {"id": a.id, "route": a.route.code if a.route else None, "route_id": a.route_id, "type": a.alert_type,
            "severity": a.severity, "title": a.title, "message": a.message, "source": a.source, "is_simulation": a.is_simulation,
            "is_forecast": True, "valid_from": a.valid_from.isoformat(), "valid_to": a.valid_to.isoformat(),
            "latitude": a.latitude, "longitude": a.longitude}


@router.get("/weather/current")
def weather_current(lat: float = Query(ge=-90, le=90), lng: float = Query(ge=-180, le=180), _: User = Depends(get_current_user)):
    try:
        raw = weather.fetch([(lat, lng)])[0]
    except weather.WeatherUnavailable:
        raise HTTPException(503, "Weather service is currently unavailable. No forecast data is shown rather than guessing.")
    return {"current": weather.describe_current(raw), "warnings": weather.derive_warnings(raw), "source": "Open-Meteo forecast"}


@router.get("/weather/route/{route_id}")
def weather_route(route_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    route = db.get(Route, route_id)
    if not route:
        raise HTTPException(404, "Route not found")
    try:
        return {**weather.route_weather(route), "source": "Open-Meteo forecast"}
    except weather.WeatherUnavailable:
        raise HTTPException(503, "Weather service is currently unavailable.")


@router.get("/weather/alerts")
def weather_alerts(route_id: int | None = None, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return [alert_dict(a) for a in weather.active_alerts(db, route_id)]


@router.post("/weather/refresh")
def weather_refresh(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("control", "admin"))):
    result = weather.poll_all_routes(db)
    audit(db, "weather.refresh", user.id, "weather", None, {"created": result["created"]}, request, commit=True)
    return result


@router.get("/weather/status")
def weather_status(_: User = Depends(get_current_user)):
    return weather.status()


# ------------------------------ notifications
@router.get("/notifications")
def list_notifications(unread_only: bool = False, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(200)
    if unread_only:
        q = q.where(Notification.read_at.is_(None))
    return [notification_dict(n) for n in db.scalars(q)]


@router.post("/notifications/{nid}/read")
def mark_read(nid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    n = db.get(Notification, nid)
    if not n or n.user_id != user.id:
        raise HTTPException(404, "Notification not found")
    n.read_at = n.read_at or datetime.now(timezone.utc)
    db.commit()
    return {"ok": True}


@router.post("/notifications/read-all")
def mark_all_read(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    db.execute(update(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))
               .values(read_at=datetime.now(timezone.utc)))
    db.commit()
    return {"ok": True}


class BroadcastIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    body: str = Field(min_length=2, max_length=2000)
    severity: str = "medium"
    route_id: int | None = None
    transport_type: str | None = None
    driver_user_id: int | None = None


def broadcast_to_drivers(db: Session, sender: User, data: BroadcastIn, request: Request | None) -> int:
    if data.severity not in SEVERITIES:
        raise HTTPException(422, "Unknown severity")
    q = select(Driver.user_id).join(Shift, Shift.driver_id == Driver.id).where(Shift.ended_at.is_(None))
    if data.route_id:
        q = q.where(Shift.route_id == data.route_id)
    if data.transport_type:
        q = q.where(Shift.transport_type == data.transport_type)
    uids = [data.driver_user_id] if data.driver_user_id else list(db.scalars(q))
    if not uids:
        raise HTTPException(422, "No drivers currently on shift match that selection.")
    notify_users(db, uids, kind="instruction", title=data.title, body=data.body, severity=data.severity, sender_id=sender.id)
    audit(db, "notification.broadcast", sender.id, "notification", None, {"recipients": len(uids), "title": data.title}, request, commit=True)
    return len(uids)


@router.post("/notifications/broadcast")
def broadcast(data: BroadcastIn, request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("control", "admin"))):
    return {"recipients": broadcast_to_drivers(db, user, data, request)}


# ------------------------------ analytics & simulation
@router.get("/analytics/summary")
def analytics_summary(days: int = Query(30, ge=1, le=365), include_simulation: bool = True, db: Session = Depends(get_db),
                      _: User = Depends(require_roles("control", "admin"))):
    return analytics.summary(db, days, include_simulation)


class SimIn(BaseModel):
    scenario: str


@router.get("/simulation/scenarios")
def sim_scenarios(_: User = Depends(require_roles("control", "admin"))):
    return {k: v["label"] for k, v in simulation.SCENARIOS.items()}


@router.post("/simulation/run")
def sim_run(data: SimIn, db: Session = Depends(get_db), user: User = Depends(require_roles("control", "admin"))):
    return simulation.run(db, data.scenario, user)


@router.post("/simulation/clear")
def sim_clear(db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "control"))):
    return simulation.clear(db, user)


# ------------------------------ websocket
ws_router = APIRouter()


@ws_router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str | None = None):
    if not token:  # cookie auth: block cross-site WebSocket hijacking
        origin = ws.headers.get("origin")
        if origin and urlparse(origin).netloc != ws.headers.get("host"):
            await ws.close(code=4403)
            return
    db = SessionLocal()
    try:
        user = user_from_token(db, token or ws.cookies.get(COOKIE_NAME))
        uid, role = (user.id, user.role) if user else (None, None)
    finally:
        db.close()
    if not uid:
        await ws.close(code=4401)
        return
    await manager.connect(ws, uid, role)
    try:
        await ws.send_json({"type": "hello", "role": role})
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(ws, uid)
