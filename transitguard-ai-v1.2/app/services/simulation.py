"""Simulation mode: demonstrates workflows without creating real-world alerts.

Everything created here is flagged is_simulation=True, labelled [SIMULATION] in the UI
and notifications, and never emailed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ..models import Driver, Incident, Notification, Route, Shift, User, Vehicle, WeatherAlert
from .audit import audit
from .incidents import create_incident, current_shift
from .settings_store import get_setting
from .weather import store_route_alert

SCENARIOS = {
    "bus_breakdown": {"label": "Bus breakdown", "transport": "bus",
                      "text": "My bus engine has stopped working and won't restart. Passengers are on board, hazard lights on.",
                      "location": (53.4668, -2.2339)},
    "train_emergency": {"label": "Train passenger emergency", "transport": "train",
                        "text": "A passenger has collapsed in coach C and is not responding. Train is stationary at the platform.",
                        "location": (53.4775, -2.2309)},
    "track_obstruction": {"label": "Track obstruction", "transport": "train",
                          "text": "A tree has fallen across the railway ahead near Marsden. Obstruction on the line, I have stopped short.",
                          "location": (53.6031, -1.9300)},
    "driver_sos": {"label": "Driver SOS (alerts nearby colleagues)", "transport": "bus", "text": None,
                   "location": (53.4565, -2.2245)},
    "severe_weather": {"label": "Severe weather (all routes)", "transport": None, "text": None, "location": None},
}


def _ensure_shift(db: Session, user: User, transport: str) -> None:
    if current_shift(db, user.driver):
        return
    v = db.scalar(select(Vehicle).where(Vehicle.transport_type == transport, Vehicle.is_active.is_(True)))
    r = db.scalar(select(Route).where(Route.transport_type == transport, Route.is_active.is_(True)))
    if not v or not r:
        raise HTTPException(422, f"No {transport} vehicle/route configured for simulation.")
    db.add(Shift(driver_id=user.driver.id, vehicle_id=v.id, route_id=r.id, transport_type=transport, shift_reference="SIM"))
    db.commit()


def run(db: Session, scenario: str, actor: User) -> dict:
    if not get_setting(db, "simulation").get("enabled", True):
        raise HTTPException(403, "Simulation mode is disabled by the administrator.")
    if scenario not in SCENARIOS:
        raise HTTPException(422, f"Unknown scenario. Choose one of: {', '.join(SCENARIOS)}")
    sc = SCENARIOS[scenario]
    audit(db, "simulation.run", actor.id, "simulation", scenario, commit=True)
    if scenario == "severe_weather":
        now = datetime.now(timezone.utc)
        created = 0
        for route in db.scalars(select(Route).where(Route.is_active.is_(True))):
            warns = [{"type": "heavy_rain", "severity": "high", "title": "Heavy rain", "details": "SIMULATED up to 12 mm/h",
                      "valid_from": now.isoformat(), "valid_to": (now + timedelta(hours=6)).isoformat()},
                     {"type": "strong_wind", "severity": "high", "title": "Strong winds", "details": "SIMULATED gusts up to 85 km/h",
                      "valid_from": now.isoformat(), "valid_to": (now + timedelta(hours=6)).isoformat()}]
            if route.transport_type == "train":
                warns.append({"type": "flooding", "severity": "high", "title": "Flood risk", "details": "SIMULATED 45 mm in 12 h",
                              "valid_from": now.isoformat(), "valid_to": (now + timedelta(hours=12)).isoformat()})
            for w in warns:
                if store_route_alert(db, route, w, source="SIMULATION", is_simulation=True):
                    created += 1
        return {"scenario": scenario, "weather_alerts_created": created}

    user = db.scalar(select(User).join(Driver).where(User.role == "driver", Driver.transport_type == sc["transport"], User.is_active.is_(True)))
    if not user:
        raise HTTPException(422, f"No active {sc['transport']} driver account for simulation.")
    if not user.location_consent:
        user.location_consent = True  # demo driver accounts consent to location for the pilot
        db.commit()
    _ensure_shift(db, user, sc["transport"])
    if scenario == "driver_sos":
        inc = create_incident(db, user=user, description="EMERGENCY SOS — Threat to driver safety. (simulation drill)",
                              transport_type="bus", source="sos", driver_category="driver_threat", latitude=sc["location"][0],
                              longitude=sc["location"][1], is_simulation=True, is_sos=True)
        return {"scenario": scenario, "incident_id": inc.id, "reference": inc.reference, "severity": inc.severity}
    inc = create_incident(db, user=user, description=sc["text"], transport_type=sc["transport"], source="simulation",
                          latitude=sc["location"][0], longitude=sc["location"][1], is_simulation=True)
    return {"scenario": scenario, "incident_id": inc.id, "reference": inc.reference, "severity": inc.severity}


def clear(db: Session, actor: User) -> dict:
    n_inc = len(list(db.scalars(select(Incident.id).where(Incident.is_simulation.is_(True)))))
    from ..models import SosDispatch, SosResponse
    sim_ids = select(Incident.id).where(Incident.is_simulation.is_(True))
    db.execute(delete(SosDispatch).where(SosDispatch.incident_id.in_(sim_ids)))
    db.execute(delete(SosResponse).where(SosResponse.incident_id.in_(sim_ids)))
    for inc in db.scalars(select(Incident).where(Incident.is_simulation.is_(True))):
        db.delete(inc)
    db.execute(delete(Notification).where(Notification.is_simulation.is_(True)))
    db.execute(delete(WeatherAlert).where(WeatherAlert.is_simulation.is_(True)))
    db.flush()
    sim_shifts = select(Shift.id).where(Shift.shift_reference == "SIM")
    db.execute(update(Incident).where(Incident.shift_id.in_(sim_shifts)).values(shift_id=None))
    db.execute(delete(Shift).where(Shift.shift_reference == "SIM"))
    audit(db, "simulation.clear", actor.id, "simulation", None, {"incidents": n_inc})
    db.commit()
    return {"incidents_removed": n_inc}
