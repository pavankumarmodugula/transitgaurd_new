"""Incident lifecycle: creation (text/voice/image/SOS), triage, assignment, status, messaging."""
from __future__ import annotations

from datetime import datetime, timezone

import logging

from fastapi import HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import (ACTIVE_STATUSES, SEVERITIES, STATUSES, AIAnalysisResult, ControlRoomAssignment, Driver, Incident,
                      IncidentAttachment, IncidentCategory, IncidentStatusHistory, Route, Shift, User, Vehicle)
from .ai import AI_DISCLAIMER, analyze_report, approved_recommendations
from .audit import audit
from .notify import broadcast_incident, control_room_user_ids, maybe_email_incident, notify_users
from .storage import save_encrypted

log = logging.getLogger("transitguard.incidents")


def current_shift(db: Session, driver: Driver | None) -> Shift | None:
    if not driver:
        return None
    return db.scalar(select(Shift).where(Shift.driver_id == driver.id, Shift.ended_at.is_(None)).order_by(Shift.started_at.desc()))


def active_category_codes(db: Session) -> set[str]:
    return set(db.scalars(select(IncidentCategory.code).where(IncidentCategory.is_active.is_(True))))


def category_by_code(db: Session, code: str | None) -> IncidentCategory | None:
    return db.scalar(select(IncidentCategory).where(IncidentCategory.code == code)) if code else None


def preview_analysis(db: Session, text: str, transport_type: str, images=None, driver_category: str | None = None) -> dict:
    a = analyze_report(text, transport_type, images=images, driver_category=driver_category, allowed_codes=active_category_codes(db))
    return a.to_dict()


def create_incident(db: Session, *, user: User, description: str, transport_type: str | None = None, source: str = "text",
                    driver_category: str | None = None, latitude: float | None = None, longitude: float | None = None,
                    location_text: str | None = None, files: list[tuple[bytes, str, str, str]] | None = None,
                    is_simulation: bool = False, is_sos: bool = False, vehicle_id: int | None = None,
                    route_id: int | None = None, request: Request | None = None) -> Incident:
    """files: list of (data, content_type, kind, original_filename)."""
    files = files or []
    driver = user.driver
    shift = current_shift(db, driver)
    transport_type = transport_type or (shift.transport_type if shift else (driver.transport_type if driver else "bus"))
    if transport_type not in ("bus", "train"):
        raise HTTPException(422, "transport_type must be bus or train")
    description = (description or "").strip()
    if not description and not files:
        raise HTTPException(422, "Describe the incident or attach a photo or recording.")
    if len(description) > 4000:
        raise HTTPException(422, "Description is too long (max 4000 characters).")
    if not user.location_consent:
        latitude = longitude = None  # UK GDPR: only store location with explicit consent
    if latitude is not None and not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        latitude = longitude = None

    images = [(d, ct) for d, ct, kind, _ in files if kind == "image"]
    analysis = analyze_report(description, transport_type, images=images, driver_category=driver_category,
                              allowed_codes=active_category_codes(db), use_llm=not is_sos, user_id=user.id)
    severity = "critical" if is_sos else analysis.severity
    category = category_by_code(db, analysis.category_code)
    if is_sos:
        # SOS is plain code: the driver's chosen emergency type is the category and it is always critical.
        analysis.ai_severity = "critical"
        who = user.full_name
        where = f" on {shift.vehicle.fleet_number} (route {shift.route.code})" if shift else ""
        extra = description.split(".", 1)[1].strip() if "." in description else ""
        analysis.summary = (f"SOS raised by {who}{where}: {category.name if category else 'Emergency'}."
                            + (f" Driver note: {extra}" if extra else "") + (" Location attached." if latitude is not None else " No GPS position."))
        analysis.provider = "rules"
    if is_sos and category is not None and severity != analysis.severity:
        analysis.recommendations = approved_recommendations(category.code, "critical", transport_type)

    title = (("SOS: " if is_sos else "") + (category.name if category else "Incident"))[:200]
    inc = Incident(reference="pending", driver_id=driver.id if driver else None,
                   vehicle_id=vehicle_id or (shift.vehicle_id if shift else None),
                   route_id=route_id or (shift.route_id if shift else None), shift_id=shift.id if shift else None,
                   category_id=category.id if category else None, transport_type=transport_type, title=title,
                   description=description or "(photo/recording report — see attachments)", source=source,
                   ai_summary=analysis.summary, ai_severity=analysis.ai_severity, severity=severity, status="open",
                   latitude=latitude, longitude=longitude, location_text=(location_text or analysis.extracted.get("location_mentioned")),
                   extracted=analysis.extracted, recommendations=analysis.recommendations, assigned_team=None,
                   is_sos=is_sos, is_simulation=is_simulation)
    db.add(inc)
    db.flush()
    inc.reference = f"TG-{datetime.now(timezone.utc).year}-{inc.id:06d}"
    db.add(AIAnalysisResult(incident_id=inc.id, provider=analysis.provider, model=analysis.model, category_code=analysis.category_code,
                            severity=analysis.severity, confidence=analysis.confidence, summary=analysis.summary,
                            extracted=analysis.extracted, recommendations=analysis.recommendations,
                            safety_floor_applied=analysis.safety_floor_applied, error=analysis.error))
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=None, to_status="open", changed_by=user.id,
                                 note=f"Reported via {source}" + (" (SIMULATION)" if is_simulation else "")))
    for data, ctype, kind, fname in files:
        db.add(IncidentAttachment(incident_id=inc.id, kind=kind, original_filename=fname[:255], stored_name=save_encrypted(data),
                                  content_type=ctype, size_bytes=len(data), uploaded_by=user.id))
    audit(db, "incident.sos" if is_sos else "incident.create", user.id, "incident", inc.id,
          {"severity": severity, "category": analysis.category_code, "provider": analysis.provider, "simulation": is_simulation},
          request)
    db.commit()
    db.refresh(inc)

    prefix = "[SIMULATION] " if is_simulation else ""
    sev_word = severity.upper()
    notify_users(db, control_room_user_ids(db), kind="sos" if is_sos else "incident", severity=severity, incident_id=inc.id,
                 is_simulation=is_simulation, title=f"{prefix}{sev_word}: {inc.title} ({inc.reference})",
                 body=f"{inc.ai_summary}\nVehicle {inc.vehicle.fleet_number if inc.vehicle else '-'} · Route {inc.route.code if inc.route else '-'}")
    notify_users(db, [user.id], kind="incident", severity="low", incident_id=inc.id, is_simulation=is_simulation,
                 title=f"{prefix}Report {inc.reference} received",
                 body="The control room has been notified. Follow approved procedures while you wait for instructions."
                      + (" If life is at risk, call 999 now." if severity == "critical" else ""))
    broadcast_incident("created", inc)
    maybe_email_incident(db, inc)
    if is_sos:
        from . import sos
        try:
            sos.start(db, inc)
        except Exception as exc:  # the incident and in-app alerts already exist; never lose the SOS
            db.rollback()
            log.error("SOS dispatch error for %s: %s", inc.reference, exc)
    else:
        _persist(db, inc)
    return inc


def _persist(db: Session, inc: Incident) -> None:
    from .records import save_incident_record
    try:
        save_incident_record(db, inc)
    except Exception as exc:
        log.warning("record save failed: %s", exc)


def can_view(user: User, inc: Incident) -> bool:
    if user.role in ("control", "admin"):
        return True
    return bool(user.driver and inc.driver_id == user.driver.id)


def get_incident_for(db: Session, user: User, incident_id: int) -> Incident:
    inc = db.get(Incident, incident_id)
    if not inc or not can_view(user, inc):
        raise HTTPException(404, "Incident not found")
    return inc


def _driver_uid(inc: Incident) -> int | None:
    return inc.driver.user_id if inc.driver else None


def change_status(db: Session, inc: Incident, user: User, new_status: str, note: str | None = None,
                  resolution: str | None = None, request: Request | None = None) -> Incident:
    if new_status not in STATUSES:
        raise HTTPException(422, f"Unknown status {new_status}")
    if new_status == inc.status:
        raise HTTPException(422, "Incident already has that status.")
    if new_status in ("resolved", "closed", "cancelled") and not (resolution or inc.resolution_details):
        raise HTTPException(422, "Resolution details are required to resolve or close an incident.")
    if new_status == "closed" and inc.status not in ("resolved", "cancelled"):
        raise HTTPException(422, "Only resolved incidents can be closed.")
    old = inc.status
    inc.status = new_status
    if resolution:
        inc.resolution_details = resolution.strip()[:4000]
    inc.resolved_at = datetime.now(timezone.utc) if new_status in ("resolved", "closed", "cancelled") else None
    if new_status in ("resolved", "closed", "cancelled"):
        inc.sos_next_check_at = None
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=old, to_status=new_status, changed_by=user.id, note=note))
    audit(db, "incident.status", user.id, "incident", inc.id, {"from": old, "to": new_status}, request)
    db.commit()
    uid = _driver_uid(inc)
    if uid:
        body = f"Status changed from {old.replace('_', ' ')} to {new_status.replace('_', ' ')}."
        if note:
            body += f"\nNote from control: {note}"
        if resolution and new_status in ("resolved", "closed"):
            body += f"\nResolution: {resolution}"
        notify_users(db, [uid], kind="incident", severity="low" if new_status in ("resolved", "closed") else inc.severity,
                     incident_id=inc.id, sender_id=user.id, is_simulation=inc.is_simulation,
                     title=f"{inc.reference}: {new_status.replace('_', ' ').title()}", body=body)
    broadcast_incident("updated", inc)
    _persist(db, inc)
    return inc


def assign(db: Session, inc: Incident, user: User, team: str, operator_id: int | None = None, notes: str | None = None,
           request: Request | None = None) -> Incident:
    team = (team or "").strip()
    if not team:
        raise HTTPException(422, "Choose a team to assign.")
    if operator_id:
        op = db.get(User, operator_id)
        if not op or op.role not in ("control", "admin"):
            raise HTTPException(422, "Operator must be a control-room user.")
    db.add(ControlRoomAssignment(incident_id=inc.id, operator_id=operator_id or user.id, team=team, notes=notes, assigned_by=user.id))
    inc.assigned_team = team
    inc.assigned_operator_id = operator_id or user.id
    old = inc.status
    if inc.status in ("open", "acknowledged"):
        inc.status = "assigned"
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=old, to_status=inc.status, changed_by=user.id,
                                 note=f"Assigned to {team}" + (f": {notes}" if notes else "")))
    audit(db, "incident.assign", user.id, "incident", inc.id, {"team": team, "operator_id": operator_id}, request)
    db.commit()
    uid = _driver_uid(inc)
    if uid:
        notify_users(db, [uid], kind="incident", severity=inc.severity, incident_id=inc.id, sender_id=user.id,
                     is_simulation=inc.is_simulation, title=f"{inc.reference}: assigned to {team}",
                     body=f"Control room has assigned {team} to your report." + (f"\n{notes}" if notes else ""))
    broadcast_incident("updated", inc)
    _persist(db, inc)
    return inc


def override(db: Session, inc: Incident, user: User, category_code: str | None, severity: str | None, reason: str,
             request: Request | None = None) -> Incident:
    if not reason or not reason.strip():
        raise HTTPException(422, "A reason is required to override the AI assessment.")
    changes = {}
    if category_code:
        cat = category_by_code(db, category_code)
        if not cat:
            raise HTTPException(422, "Unknown category")
        if cat.id != inc.category_id:
            changes["category"] = [inc.category.code if inc.category else None, cat.code]
            inc.category_id = cat.id
            inc.title = ("SOS: " if inc.is_sos else "") + cat.name
    if severity:
        if severity not in SEVERITIES:
            raise HTTPException(422, "Unknown severity")
        if severity != inc.severity:
            changes["severity"] = [inc.severity, severity]
            inc.severity = severity
            inc.severity_overridden = True
    if not changes:
        raise HTTPException(422, "No changes to apply.")
    db.flush()
    db.refresh(inc)
    inc.recommendations = approved_recommendations(inc.category.code if inc.category else "operational_other", inc.severity, inc.transport_type)
    db.add(AIAnalysisResult(incident_id=inc.id, provider="human-override", category_code=inc.category.code if inc.category else None,
                            severity=inc.severity, confidence=1.0, summary=inc.ai_summary, extracted=inc.extracted,
                            recommendations=inc.recommendations, overridden_by=user.id, override_reason=reason.strip()))
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status, changed_by=user.id,
                                 note=f"AI assessment overridden ({', '.join(f'{k}: {v[0]} → {v[1]}' for k, v in changes.items())}). Reason: {reason}"))
    audit(db, "incident.override", user.id, "incident", inc.id, {"changes": changes, "reason": reason}, request)
    db.commit()
    broadcast_incident("updated", inc)
    _persist(db, inc)
    return inc


def message_driver(db: Session, inc: Incident, user: User, title: str, body: str, request: Request | None = None) -> None:
    uid = _driver_uid(inc)
    if not uid:
        raise HTTPException(422, "This incident has no driver to message.")
    if not body.strip():
        raise HTTPException(422, "Message cannot be empty.")
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status, changed_by=user.id,
                                 note=f"Instruction sent to driver: {title} — {body}"))
    audit(db, "incident.message", user.id, "incident", inc.id, {"title": title}, request)
    db.commit()
    notify_users(db, [uid], kind="instruction", severity=inc.severity, incident_id=inc.id, sender_id=user.id,
                 is_simulation=inc.is_simulation, title=f"Control instruction · {inc.reference}: {title.strip() or 'Instruction'}",
                 body=body.strip()[:2000])


def add_driver_update(db: Session, inc: Incident, user: User, note: str, request: Request | None = None) -> None:
    if not note.strip():
        raise HTTPException(422, "Update cannot be empty.")
    db.add(IncidentStatusHistory(incident_id=inc.id, from_status=inc.status, to_status=inc.status, changed_by=user.id,
                                 note=f"Driver update: {note.strip()[:2000]}"))
    audit(db, "incident.driver_update", user.id, "incident", inc.id, {}, request)
    db.commit()
    notify_users(db, control_room_user_ids(db), kind="incident", severity=inc.severity, incident_id=inc.id,
                 is_simulation=inc.is_simulation, title=f"Driver update · {inc.reference}", body=note.strip()[:500])
    broadcast_incident("updated", inc)


def query_incidents(db: Session, user: User, *, severity: str | None = None, status: str | None = None,
                    vehicle_id: int | None = None, route_id: int | None = None, category_id: int | None = None,
                    transport_type: str | None = None, active_only: bool = False, q: str | None = None,
                    simulation: str | None = None, limit: int = 200):
    stmt = select(Incident).order_by(Incident.created_at.desc())
    if user.role == "driver":
        stmt = stmt.where(Incident.driver_id == (user.driver.id if user.driver else -1))
    if severity:
        stmt = stmt.where(Incident.severity == severity)
    if status:
        stmt = stmt.where(Incident.status == status)
    if active_only:
        stmt = stmt.where(Incident.status.in_(ACTIVE_STATUSES))
    if vehicle_id:
        stmt = stmt.where(Incident.vehicle_id == vehicle_id)
    if route_id:
        stmt = stmt.where(Incident.route_id == route_id)
    if category_id:
        stmt = stmt.where(Incident.category_id == category_id)
    if transport_type:
        stmt = stmt.where(Incident.transport_type == transport_type)
    if simulation == "hide":
        stmt = stmt.where(Incident.is_simulation.is_(False))
    elif simulation == "only":
        stmt = stmt.where(Incident.is_simulation.is_(True))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Incident.reference.ilike(like), Incident.description.ilike(like), Incident.ai_summary.ilike(like),
                              Incident.location_text.ilike(like)))
    return list(db.scalars(stmt.limit(min(limit, 1000))))


def incident_dict(inc: Incident, detail: bool = False) -> dict:
    d = {"id": inc.id, "reference": inc.reference, "title": inc.title, "transport_type": inc.transport_type,
         "category": inc.category.code if inc.category else None, "category_name": inc.category.name if inc.category else None,
         "severity": inc.severity, "ai_severity": inc.ai_severity, "severity_overridden": inc.severity_overridden,
         "status": inc.status, "is_sos": inc.is_sos, "is_simulation": inc.is_simulation, "source": inc.source,
         "description": inc.description, "ai_summary": inc.ai_summary, "ai_disclaimer": AI_DISCLAIMER,
         "recommendations": inc.recommendations, "extracted": inc.extracted,
         "latitude": inc.latitude, "longitude": inc.longitude, "location_text": inc.location_text,
         "vehicle": inc.vehicle.fleet_number if inc.vehicle else None, "vehicle_id": inc.vehicle_id,
         "route": inc.route.code if inc.route else None, "route_id": inc.route_id,
         "driver": inc.driver.user.full_name if inc.driver else None, "driver_id": inc.driver_id,
         "assigned_team": inc.assigned_team, "assigned_operator": inc.assigned_operator.full_name if inc.assigned_operator else None,
         "resolution_details": inc.resolution_details,
         "created_at": inc.created_at.isoformat() if inc.created_at else None,
         "updated_at": inc.updated_at.isoformat() if inc.updated_at else None,
         "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
         "sos_stage": inc.sos_stage, "storage_key": inc.storage_key}
    if detail:
        d["history"] = [{"from": h.from_status, "to": h.to_status, "note": h.note, "by": h.user.full_name if h.user else None,
                         "at": h.created_at.isoformat()} for h in inc.history]
        d["attachments"] = [{"id": a.id, "kind": a.kind, "filename": a.original_filename, "content_type": a.content_type,
                             "size": a.size_bytes, "url": f"/api/attachments/{a.id}"} for a in inc.attachments]
        d["analyses"] = [{"provider": a.provider, "model": a.model, "category": a.category_code, "severity": a.severity,
                          "confidence": a.confidence, "safety_floor_applied": a.safety_floor_applied, "error": a.error,
                          "override_reason": a.override_reason, "at": a.created_at.isoformat()} for a in inc.analyses]
        d["assignments"] = [{"team": a.team, "operator": a.operator.full_name if a.operator else None, "notes": a.notes,
                             "at": a.assigned_at.isoformat()} for a in inc.assignments]
    return d


def vehicles_routes_for(db: Session, transport_type: str | None = None):
    vq = select(Vehicle).where(Vehicle.is_active.is_(True)).order_by(Vehicle.fleet_number)
    rq = select(Route).where(Route.is_active.is_(True)).order_by(Route.code)
    if transport_type:
        vq, rq = vq.where(Vehicle.transport_type == transport_type), rq.where(Route.transport_type == transport_type)
    return list(db.scalars(vq)), list(db.scalars(rq))
