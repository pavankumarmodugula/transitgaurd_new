"""In-app notifications, WebSocket pushes and optional email."""
from __future__ import annotations

import logging
import smtplib
import threading
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Incident, Notification, User
from ..ws import manager
from .settings_store import get_setting

log = logging.getLogger("transitguard.notify")
settings = get_settings()


def notification_dict(n: Notification) -> dict:
    return {"id": n.id, "kind": n.kind, "severity": n.severity, "title": n.title, "body": n.body,
            "incident_id": n.incident_id, "is_simulation": n.is_simulation, "read": n.read_at is not None,
            "created_at": n.created_at.isoformat() if n.created_at else None,
            "sender": n.sender.full_name if n.sender else None}


def notify_users(db: Session, user_ids: list[int], *, kind: str, title: str, body: str, severity: str = "low",
                 incident_id: int | None = None, sender_id: int | None = None, is_simulation: bool = False) -> list[Notification]:
    rows = [Notification(user_id=uid, kind=kind, title=title, body=body, severity=severity, incident_id=incident_id,
                         sender_id=sender_id, is_simulation=is_simulation) for uid in set(user_ids)]
    db.add_all(rows)
    db.commit()
    for n in rows:
        manager.push_to_users([n.user_id], {"type": "notification", "notification": notification_dict(n)})
    return rows


def control_room_user_ids(db: Session) -> list[int]:
    return list(db.scalars(select(User.id).where(User.role.in_(("control", "admin")), User.is_active.is_(True))))


def incident_event(event: str, incident: Incident) -> dict:
    return {"type": "incident", "event": event, "incident": {
        "id": incident.id, "reference": incident.reference, "title": incident.title, "severity": incident.severity,
        "status": incident.status, "transport_type": incident.transport_type, "is_sos": incident.is_sos,
        "is_simulation": incident.is_simulation, "latitude": incident.latitude, "longitude": incident.longitude,
        "category": incident.category.name if incident.category else None,
        "vehicle": incident.vehicle.fleet_number if incident.vehicle else None,
        "route": incident.route.code if incident.route else None,
        "created_at": incident.created_at.isoformat() if incident.created_at else None}}


def broadcast_incident(event: str, incident: Incident) -> None:
    msg = incident_event(event, incident)
    manager.push_to_roles(("control", "admin"), msg)
    if incident.driver and incident.driver.user_id:
        manager.push_to_users([incident.driver.user_id], msg)


def maybe_email_incident(db: Session, incident: Incident) -> None:
    """Email control-room staff about an incident, when configured. Never for simulations."""
    cfg = get_setting(db, "notifications")
    if incident.is_simulation or not cfg.get("email_enabled") or not settings.smtp_host:
        return
    if incident.severity not in cfg.get("email_on_severities", []):
        return
    recipients = list(db.scalars(select(User.email).where(User.role.in_(("control", "admin")), User.is_active.is_(True))))
    recipients += cfg.get("extra_email_recipients", [])
    subject = f"[TransitGuard {incident.severity.upper()}] {incident.reference}: {incident.title}"
    body = (f"{incident.ai_summary or incident.description}\n\nVehicle: {incident.vehicle.fleet_number if incident.vehicle else '-'}\n"
            f"Route: {incident.route.code if incident.route else '-'}\nStatus: {incident.status}\n\n"
            "Open the TransitGuard control-room dashboard to manage this incident.\n"
            "AI assessments are unverified; follow approved operator procedures.")
    send_email_async(recipients, subject, body)


def send_email_async(recipients: list[str], subject: str, body: str) -> None:
    def _send():
        try:
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = settings.smtp_from, ", ".join(recipients), subject
            msg.set_content(body)
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as s:
                if settings.smtp_use_tls:
                    s.starttls()
                if settings.smtp_user:
                    s.login(settings.smtp_user, settings.smtp_password)
                s.send_message(msg)
        except Exception as exc:
            log.warning("Email send failed: %s", exc)

    if recipients:
        threading.Thread(target=_send, daemon=True).start()
