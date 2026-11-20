"""SOS alerting — plain code, no AI anywhere in this path.

Flow (from the cost/approach document):
  1. Driver holds SOS for two seconds → critical incident created (rule-based only).
  2. Control is alerted at once: in-app live alert + push + SMS.
  3. Nearest on-shift colleagues (stage 1 radius) get an in-app live alert + push.
  4. If no colleague replies within SOS_REPLY_WAIT_SECONDS, the search widens (next radius) and SMS is sent too.
     The last stage (radius 0) alerts every on-shift colleague.
  5. A colleague replying "On my way" stops the widening; control stays on the incident.
  6. The driver can press "I'm safe" — the SOS is cancelled, control and colleagues are told, and it is logged.
  7. Every step is written to the incident record in storage (S3 or local).
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import (Driver, DriverLocation, Incident, IncidentStatusHistory, Shift, SosDispatch, SosResponse, User)
from ..ws import manager
from .audit import audit
from .alerts import send_push, send_sms
from .notify import broadcast_incident, control_room_user_ids, notify_users
from .records import save_incident_record

log = logging.getLogger("transitguard.sos")
settings = get_settings()
LOCATION_FRESH_MINUTES = 15


def radii() -> list[float]:
    try:
        vals = [float(x) for x in settings.sos_radius_km.split(",") if x.strip()]
    except ValueError:
        vals = [5, 20, 0]
    return vals or [0]


def haversine_km(a_lat, a_lng, b_lat, b_lng) -> float:
    r = 6371.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = math.radians(b_lat - a_lat), math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sos_position(db: Session, inc: Incident) -> tuple[float, float] | None:
    if inc.latitude is not None:
        return inc.latitude, inc.longitude
    if inc.driver:
        loc = db.get(DriverLocation, inc.driver.user_id)
        if loc:
            return loc.latitude, loc.longitude
    return None


def on_shift_colleagues(db: Session, inc: Incident) -> list[tuple[User, float | None]]:
    """On-shift, active drivers (excluding the one in trouble), nearest first. Distance None = location unknown."""
    sos_uid = inc.driver.user_id if inc.driver else None
    users = list(db.scalars(select(User).join(Driver, Driver.user_id == User.id).join(Shift, Shift.driver_id == Driver.id)
                            .where(Shift.ended_at.is_(None), User.is_active.is_(True), User.role == "driver")))
    pos = sos_position(db, inc)
    fresh_after = datetime.now(timezone.utc) - timedelta(minutes=LOCATION_FRESH_MINUTES)
    out = []
    for u in {u.id: u for u in users}.values():
        if u.id == sos_uid:
            continue
        loc = db.get(DriverLocation, u.id)
        dist = None
        if pos and loc and _aware(loc.updated_at) >= fresh_after:
            dist = round(haversine_km(pos[0], pos[1], loc.latitude, loc.longitude), 2)
        out.append((u, dist))
    out.sort(key=lambda x: (x[1] is None, x[1] if x[1] is not None else 0))
    return out


def _dispatch(db: Session, inc: Incident, user: User, role: str, channel: str, stage: int, dist, status: str, detail: str):
    db.add(SosDispatch(incident_id=inc.id, recipient_id=user.id, recipient_role=role, channel=channel, stage=stage,
                       distance_km=dist, status=status, detail=detail[:1000]))


def _sos_text(inc: Incident, dist: float | None = None) -> tuple[str, str]:
    who = inc.driver.user.full_name if inc.driver else "A driver"
    veh = f" on {inc.vehicle.fleet_number}" if inc.vehicle else ""
    where = f" ({dist:.1f} km from you)" if dist is not None else ""
    cat = inc.category.name if inc.category else "Emergency"
    title = f"{'[SIMULATION] ' if inc.is_simulation else ''}SOS: {who}{veh} needs help"
    body = f"{cat}{where}. Ref {inc.reference}. Only respond when safely stopped."
    return title, body


def _alert_colleague(db: Session, inc: Incident, u: User, dist, stage: int, with_sms: bool) -> None:
    title, body = _sos_text(inc, dist)
    pos = sos_position(db, inc)
    manager.push_to_users([u.id], {"type": "sos_alert", "incident_id": inc.id, "reference": inc.reference, "title": title,
                                   "body": body, "distance_km": dist, "is_simulation": inc.is_simulation,
                                   "latitude": pos[0] if pos else None, "longitude": pos[1] if pos else None,
                                   "speak": f"SOS. A colleague needs help{' ' + str(round(dist, 1)) + ' kilometres away' if dist is not None else ''}. Respond only when stopped."})
    notify_users(db, [u.id], kind="sos", severity="critical", incident_id=inc.id, is_simulation=inc.is_simulation, title=title,
                 body=body + f"\nRespond: /driver/sos-alerts/{inc.id}")
    _dispatch(db, inc, u, "colleague", "inapp", stage, dist, "sent", "live in-app alert")
    st, det = send_push(u.push_endpoint_arn, title, body, {"incident_id": str(inc.id)}, simulate=inc.is_simulation)
    _dispatch(db, inc, u, "colleague", "push", stage, dist, st, det)
    if with_sms:
        st, det = send_sms(u.phone, f"{title}. {body}", simulate=inc.is_simulation)
        _dispatch(db, inc, u, "colleague", "sms", stage, dist, st, det)


def start(db: Session, inc: Incident) -> None:
    """Stage 1: control (in-app + push + SMS) and nearest colleagues (in-app + push)."""
    title, body = _sos_text(inc)
    for uid in control_room_user_ids(db):
        u = db.get(User, uid)
        _dispatch(db, inc, u, "control", "inapp", 1, None, "sent", "live in-app critical alert")
        st, det = send_push(u.push_endpoint_arn, title, body, {"incident_id": str(inc.id)}, simulate=inc.is_simulation)
        _dispatch(db, inc, u, "control", "push", 1, None, st, det)
        st, det = send_sms(u.phone, f"{title}. {inc.ai_summary or ''}"[:300], simulate=inc.is_simulation)
        _dispatch(db, inc, u, "control", "sms", 1, None, st, det)
    r = radii()
    colleagues = on_shift_colleagues(db, inc)
    first = [(u, d) for u, d in colleagues if r[0] == 0 or (d is not None and d <= r[0])]
    for u, d in first:
        _alert_colleague(db, inc, u, d, 1, with_sms=False)
    inc.sos_stage = 1
    inc.sos_next_check_at = datetime.now(timezone.utc) + timedelta(seconds=settings.sos_reply_wait_seconds)
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status,
                                 note=f"SOS stage 1: control alerted; {len(first)} colleague(s) within {r[0] or 'any'} km alerted"))
    db.commit()
    save_incident_record(db, inc)


def _has_helper(db: Session, inc: Incident) -> bool:
    return db.scalar(select(SosResponse).where(SosResponse.incident_id == inc.id, SosResponse.response == "on_my_way")) is not None


def escalate(db: Session, inc: Incident) -> int:
    """Widen to the next radius, alert new colleagues and SMS everyone in range who hasn't replied."""
    r = radii()
    stage = inc.sos_stage + 1
    if stage > len(r) or inc.status not in ("open", "acknowledged", "assigned", "in_progress") or _has_helper(db, inc):
        inc.sos_next_check_at = None
        db.commit()
        return 0
    radius = r[stage - 1]
    replied = set(db.scalars(select(SosResponse.user_id).where(SosResponse.incident_id == inc.id)))
    alerted = set(db.scalars(select(SosDispatch.recipient_id).where(SosDispatch.incident_id == inc.id,
                                                                     SosDispatch.recipient_role == "colleague")))
    n = 0
    for u, d in on_shift_colleagues(db, inc):
        in_range = radius == 0 or (d is not None and d <= radius)
        if not in_range or u.id in replied:
            continue
        if u.id in alerted:  # already pinged — now send the SMS fallback
            title, body = _sos_text(inc, d)
            st, det = send_sms(u.phone, f"{title}. {body}", simulate=inc.is_simulation)
            _dispatch(db, inc, u, "colleague", "sms", stage, d, st, det)
        else:
            _alert_colleague(db, inc, u, d, stage, with_sms=True)
        n += 1
    inc.sos_stage = stage
    inc.sos_next_check_at = (datetime.now(timezone.utc) + timedelta(seconds=settings.sos_reply_wait_seconds)) if stage < len(r) else None
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status,
                                 note=f"No colleague reply — SOS widened to stage {stage} ({'all on-shift' if radius == 0 else f'{radius:g} km'}); {n} colleague(s) alerted incl. SMS"))
    db.commit()
    manager.push_to_roles(("control", "admin"), {"type": "incident", "event": "sos_escalated", "incident": {"id": inc.id}})
    save_incident_record(db, inc)
    return n


def escalate_due(db: Session) -> int:
    now = datetime.now(timezone.utc)
    due = list(db.scalars(select(Incident).where(Incident.is_sos.is_(True), Incident.sos_next_check_at.is_not(None))))
    count = 0
    for inc in due:
        if _aware(inc.sos_next_check_at) <= now:
            try:
                escalate(db, inc)
                count += 1
            except Exception as exc:
                db.rollback()
                log.error("SOS escalation failed for %s: %s", inc.reference, exc)
    return count


def respond(db: Session, inc: Incident, user: User, response: str, note: str | None = None, request=None) -> SosResponse:
    if not inc.is_sos:
        raise HTTPException(422, "Not an SOS incident.")
    if response not in ("on_my_way", "cannot_help", "acknowledged"):
        raise HTTPException(422, "Unknown response.")
    if user.role == "driver":
        alerted = db.scalar(select(SosDispatch).where(SosDispatch.incident_id == inc.id, SosDispatch.recipient_id == user.id))
        if not alerted:
            raise HTTPException(403, "You were not alerted for this SOS.")
    r = SosResponse(incident_id=inc.id, user_id=user.id, response=response, note=(note or "")[:500] or None)
    db.add(r)
    label = {"on_my_way": "is on the way", "cannot_help": "cannot help", "acknowledged": "acknowledged"}[response]
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status, changed_by=user.id,
                                 note=f"{user.full_name} {label}" + (f": {note}" if note else "")))
    if response == "on_my_way":
        inc.sos_next_check_at = None  # someone is coming — stop widening; control stays on
    audit(db, "sos.respond", user.id, "incident", inc.id, {"response": response}, request)
    db.commit()
    targets = control_room_user_ids(db) + ([inc.driver.user_id] if inc.driver and response == "on_my_way" else [])
    notify_users(db, targets, kind="sos", severity="high" if response == "on_my_way" else "medium", incident_id=inc.id,
                 is_simulation=inc.is_simulation, title=f"{inc.reference}: {user.full_name} {label}",
                 body=(note or "") + ("\nHelp is coming. Stay safe and keep following procedure." if response == "on_my_way" else ""))
    broadcast_incident("updated", inc)
    save_incident_record(db, inc)
    return r


def cancel(db: Session, inc: Incident, user: User, note: str | None = None, request=None) -> Incident:
    """Driver presses "I'm safe". Logged, control told it was cancelled, alerted colleagues stood down."""
    if not inc.is_sos:
        raise HTTPException(422, "Not an SOS incident.")
    if not (user.driver and inc.driver_id == user.driver.id) and user.role not in ("control", "admin"):
        raise HTTPException(403, "Only the driver who raised the SOS (or control) can cancel it.")
    if inc.status in ("resolved", "closed", "cancelled"):
        raise HTTPException(422, "This SOS is already closed.")
    old = inc.status
    inc.status = "cancelled"
    inc.sos_next_check_at = None
    inc.resolved_at = datetime.now(timezone.utc)
    inc.resolution_details = f"Cancelled by {user.full_name}: driver reports they are safe." + (f" Note: {note}" if note else "")
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=old, to_status="cancelled", changed_by=user.id,
                                 note="I'm safe — SOS cancelled" + (f": {note}" if note else "")))
    audit(db, "sos.cancel", user.id, "incident", inc.id, {"note": note}, request)
    db.commit()
    alerted = set(db.scalars(select(SosDispatch.recipient_id).where(SosDispatch.incident_id == inc.id,
                                                                     SosDispatch.recipient_role == "colleague")))
    notify_users(db, control_room_user_ids(db) + [u for u in alerted if u], kind="sos", severity="medium", incident_id=inc.id,
                 is_simulation=inc.is_simulation, title=f"{inc.reference}: SOS CANCELLED — driver is safe",
                 body=f"{user.full_name} cancelled the SOS." + (f" Note: {note}" if note else "") + " Control: please confirm with the driver.")
    manager.push_to_users([u for u in alerted if u], {"type": "sos_cancelled", "incident_id": inc.id, "reference": inc.reference})
    broadcast_incident("updated", inc)
    save_incident_record(db, inc)
    return inc


def alert_log(db: Session, inc: Incident) -> dict:
    return {"dispatches": list(db.scalars(select(SosDispatch).where(SosDispatch.incident_id == inc.id).order_by(SosDispatch.id))),
            "responses": list(db.scalars(select(SosResponse).where(SosResponse.incident_id == inc.id).order_by(SosResponse.id)))}


def record_location(db: Session, user: User, lat: float, lng: float, accuracy: float | None, speed: float | None) -> None:
    if not user.location_consent:
        raise HTTPException(403, "Location sharing is turned off in your account.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise HTTPException(422, "Invalid coordinates.")
    from .incidents import current_shift
    shift = current_shift(db, user.driver)
    if not shift:
        raise HTTPException(409, "Location is only shared while you are on shift.")
    from ..models import GpsPing
    loc = db.get(DriverLocation, user.id)
    now = datetime.now(timezone.utc)
    if loc:
        loc.latitude, loc.longitude, loc.accuracy_m, loc.speed_ms, loc.updated_at = lat, lng, accuracy, speed, now
    else:
        db.add(DriverLocation(user_id=user.id, latitude=lat, longitude=lng, accuracy_m=accuracy, speed_ms=speed, updated_at=now))
    db.add(GpsPing(user_id=user.id, shift_id=shift.id, latitude=lat, longitude=lng, accuracy_m=accuracy, speed_ms=speed))
    db.commit()
