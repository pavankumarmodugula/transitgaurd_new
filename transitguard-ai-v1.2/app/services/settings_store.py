"""Admin-configurable system settings stored in the database."""
from __future__ import annotations

import copy

from sqlalchemy.orm import Session

from ..models import SystemSetting

DEFAULTS: dict[str, dict] = {
    "notifications": {
        "email_enabled": False,
        "email_on_severities": ["critical"],
        "extra_email_recipients": [],
        "notify_drivers_weather": True,
        "weather_min_severity": "medium",
        "notify_control_on_new_incident": True,
    },
    "teams": {
        "items": ["Emergency Response", "Security & Police Liaison", "Bus Maintenance", "Fleet Maintenance",
                  "Network Rail Infrastructure", "Signalling Control", "Electrical Control", "Railway Incident Response",
                  "Network Operations", "Customer Services", "Operations"],
    },
    "emergency_contacts": {
        "items": [
            {"name": "Emergency services (life at risk)", "number": "999", "note": "Police, fire, ambulance"},
            {"name": "British Transport Police (text)", "number": "61016", "note": "Non-emergency rail crime reports"},
            {"name": "Police non-emergency", "number": "101", "note": ""},
            {"name": "Control room (pilot demo number)", "number": "0161 496 0000", "note": "Replace with your operator's number"},
        ]
    },
    "simulation": {"enabled": True},
    "assistant": {"enabled": True},
    "retention": {"incident_days": 2555, "attachment_days": 365, "audit_days": 2555, "location_days": 365},
}


def get_setting(db: Session, key: str) -> dict:
    row = db.get(SystemSetting, key)
    base = copy.deepcopy(DEFAULTS.get(key, {}))
    if row and isinstance(row.value, dict):
        base.update(row.value)
    return base


def put_setting(db: Session, key: str, value: dict) -> dict:
    row = db.get(SystemSetting, key)
    if row:
        row.value = value
    else:
        db.add(SystemSetting(key=key, value=value))
    db.commit()
    return get_setting(db, key)
