"""Durable records in object storage: one JSON record per incident, GPS archive, audit-log archive."""
from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import AuditLog, GpsPing, Incident, SosDispatch, SosResponse
from .objectstore import get_store

log = logging.getLogger("transitguard.records")
settings = get_settings()


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def incident_record(db: Session, inc: Incident) -> dict:
    from .incidents import incident_dict
    rec = incident_dict(inc, detail=True)
    rec.pop("ai_disclaimer", None)
    if inc.is_sos:
        rec["sos"] = {
            "stage_reached": inc.sos_stage,
            "alerts": [{"to": d.recipient.full_name if d.recipient else None, "role": d.recipient_role, "channel": d.channel,
                        "stage": d.stage, "distance_km": d.distance_km, "status": d.status, "detail": d.detail,
                        "at": _aware(d.sent_at).isoformat()}
                       for d in db.scalars(select(SosDispatch).where(SosDispatch.incident_id == inc.id).order_by(SosDispatch.id))],
            "replies": [{"by": r.user.full_name, "response": r.response, "note": r.note, "at": _aware(r.created_at).isoformat()}
                        for r in db.scalars(select(SosResponse).where(SosResponse.incident_id == inc.id).order_by(SosResponse.id))],
        }
    rec["record_saved_at"] = datetime.now(timezone.utc).isoformat()
    return rec


def save_incident_record(db: Session, inc: Incident, background: bool = True) -> str:
    """Serialise now (inside the request), upload in a background thread so nothing waits on storage."""
    year = _aware(inc.created_at).year if inc.created_at else datetime.now(timezone.utc).year
    key = f"incidents/{year}/{inc.reference}.json"
    try:
        data = json.dumps(incident_record(db, inc), indent=2, default=str).encode()
    except Exception as exc:
        log.warning("could not serialise incident %s: %s", inc.reference, exc)
        return key
    if inc.storage_key != key:
        inc.storage_key = key
        db.commit()

    def _put():
        try:
            get_store().put(key, data, "application/json")
        except Exception as exc:
            log.warning("could not store incident record %s: %s", key, exc)
    if background:
        threading.Thread(target=_put, daemon=True).start()
    else:
        _put()
    return key


def flush_gps(db: Session) -> int:
    """Move buffered GPS pings from the database to storage as JSON-lines files, then delete them from the DB."""
    rows = list(db.scalars(select(GpsPing).order_by(GpsPing.id).limit(20000)))
    if not rows:
        return 0
    groups: dict = defaultdict(list)
    for r in rows:
        t = _aware(r.created_at)
        groups[(t.strftime("%Y/%m/%d/%H"), r.user_id)].append(
            {"t": t.isoformat(), "lat": r.latitude, "lng": r.longitude, "acc": r.accuracy_m, "speed": r.speed_ms, "shift": r.shift_id})
    store = get_store()
    stamp = int(datetime.now(timezone.utc).timestamp())
    for (hour, uid), pts in groups.items():
        store.put(f"gps/{hour}/user-{uid}-{stamp}.jsonl", "\n".join(json.dumps(p) for p in pts).encode(), "application/x-ndjson")
    db.execute(delete(GpsPing).where(GpsPing.id <= rows[-1].id))
    db.commit()
    return len(rows)


def archive_audit_day(db: Session, day) -> str | None:
    key = f"logs/audit/{day:%Y/%m/%d}.jsonl"
    store = get_store()
    if store.exists(key):
        return None
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    rows = list(db.scalars(select(AuditLog).where(AuditLog.created_at >= start, AuditLog.created_at < start + timedelta(days=1))
                           .order_by(AuditLog.id)))
    lines = [json.dumps({"at": _aware(a.created_at).isoformat(), "user_id": a.user_id, "action": a.action, "entity": a.entity,
                         "entity_id": a.entity_id, "details": a.details, "ip": a.ip}, default=str) for a in rows]
    store.put(key, "\n".join(lines).encode(), "application/x-ndjson")
    return key


def housekeeping(db: Session) -> dict:
    out = {"gps_flushed": 0, "audit_archived": None, "local_gps_purged": 0}
    try:
        out["gps_flushed"] = flush_gps(db)
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()
        out["audit_archived"] = archive_audit_day(db, yesterday)
        out["local_gps_purged"] = get_store().purge_older_than("gps", settings.gps_retention_days)
    except Exception as exc:
        db.rollback()
        log.warning("storage housekeeping failed: %s", exc)
        out["error"] = str(exc)
    return out
