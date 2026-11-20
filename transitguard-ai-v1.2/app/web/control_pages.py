from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api.misc import BroadcastIn, broadcast_to_drivers
from ..database import get_db
from ..models import ACTIVE_STATUSES, SEVERITIES, STATUSES, IncidentCategory, Route, Shift, User, Vehicle
from ..services import analytics, simulation, weather
from ..services import incidents as svc
from ..services.ai import active_provider
from ..services.settings_store import get_setting
from ..security import check_csrf, web_roles
from .common import redirect, render

router = APIRouter(include_in_schema=False)
control = web_roles("control", "admin")


def _int(v: str) -> int | None:
    return int(v) if v and v.isdigit() else None


@router.get("/control")
def dashboard(request: Request, severity: str = "", status: str = "", vehicle_id: str = "", route_id: str = "",
              category_id: str = "", transport_type: str = "", q: str = "", scope: str = "active", sim: str = "",
              db: Session = Depends(get_db), user: User = Depends(control)):
    incs = svc.query_incidents(db, user, severity=severity or None, status=status or None, vehicle_id=_int(vehicle_id),
                               route_id=_int(route_id), category_id=_int(category_id), transport_type=transport_type or None,
                               active_only=(scope == "active" and not status), q=q or None, simulation=sim or None, limit=300)
    all_active = svc.query_incidents(db, user, active_only=True, limit=1000)
    counts = {s: sum(1 for i in all_active if i.severity == s) for s in SEVERITIES}
    shifts = list(db.scalars(select(Shift).where(Shift.ended_at.is_(None)).order_by(Shift.started_at.desc())))
    filters = dict(severity=severity, status=status, vehicle_id=vehicle_id, route_id=route_id, category_id=category_id,
                   transport_type=transport_type, q=q, scope=scope, sim=sim)
    return render(request, "control/dashboard.html", incidents=incs, counts=counts, active_total=len(all_active), shifts=shifts,
                  alerts=weather.active_alerts(db), filters=filters, severities=SEVERITIES, statuses=STATUSES,
                  vehicles=list(db.scalars(select(Vehicle).order_by(Vehicle.fleet_number))),
                  routes=list(db.scalars(select(Route).order_by(Route.code))),
                  categories=list(db.scalars(select(IncidentCategory).order_by(IncidentCategory.name))),
                  scenarios=simulation.SCENARIOS, sim_enabled=get_setting(db, "simulation").get("enabled", True),
                  ai_provider=active_provider(), weather_status=weather.status())


@router.get("/control/map")
def map_page(request: Request, user: User = Depends(control)):
    return render(request, "control/map.html")


@router.get("/control/incidents/{incident_id}")
def incident_page(incident_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(control)):
    inc = svc.get_incident_for(db, user, incident_id)
    operators = list(db.scalars(select(User).where(User.role.in_(("control", "admin")), User.is_active.is_(True)).order_by(User.full_name)))
    cats = list(db.scalars(select(IncidentCategory).where(IncidentCategory.transport_type.in_(("all", inc.transport_type)))
                           .order_by(IncidentCategory.name)))
    from ..services import sos as sos_svc
    return render(request, "control/incident.html", inc=inc, operators=operators, teams=get_setting(db, "teams")["items"],
                  sos_log=sos_svc.alert_log(db, inc) if inc.is_sos else None,
                  categories=cats, severities=SEVERITIES, statuses=STATUSES, active_statuses=ACTIVE_STATUSES)


def _act(incident_id: int, fn, ok: str):
    try:
        fn()
    except HTTPException as exc:
        return redirect(f"/control/incidents/{incident_id}", exc.detail, "error")
    return redirect(f"/control/incidents/{incident_id}", ok)


@router.post("/control/incidents/{incident_id}/assign")
def assign(incident_id: int, request: Request, team: str = Form(...), operator_id: str = Form(""), notes: str = Form(""),
           csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    return _act(incident_id, lambda: svc.assign(db, inc, user, team, _int(operator_id), notes or None, request), f"Assigned to {team}.")


@router.post("/control/incidents/{incident_id}/status")
def status(incident_id: int, request: Request, status: str = Form(...), note: str = Form(""), resolution_details: str = Form(""),
           csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    return _act(incident_id, lambda: svc.change_status(db, inc, user, status, note or None, resolution_details or None, request),
                f"Status updated to {status.replace('_', ' ')}.")


@router.post("/control/incidents/{incident_id}/override")
def override(incident_id: int, request: Request, category_code: str = Form(""), severity: str = Form(""), reason: str = Form(""),
             csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    return _act(incident_id, lambda: svc.override(db, inc, user, category_code or None, severity or None, reason, request),
                "AI assessment overridden and recorded.")


@router.post("/control/incidents/{incident_id}/message")
def message(incident_id: int, request: Request, title: str = Form("Instruction"), body: str = Form(...),
            csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    return _act(incident_id, lambda: svc.message_driver(db, inc, user, title, body, request), "Instruction sent to the driver.")


@router.get("/control/broadcast")
def broadcast_page(request: Request, db: Session = Depends(get_db), user: User = Depends(control)):
    shifts = list(db.scalars(select(Shift).where(Shift.ended_at.is_(None))))
    return render(request, "control/broadcast.html", routes=list(db.scalars(select(Route).order_by(Route.code))), shifts=shifts,
                  severities=SEVERITIES)


@router.post("/control/broadcast")
def broadcast_submit(request: Request, title: str = Form(...), body: str = Form(...), severity: str = Form("medium"),
                     route_id: str = Form(""), transport_type: str = Form(""), driver_user_id: str = Form(""),
                     csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    try:
        n = broadcast_to_drivers(db, user, BroadcastIn(title=title, body=body, severity=severity, route_id=_int(route_id),
                                                       transport_type=transport_type or None, driver_user_id=_int(driver_user_id)), request)
    except (HTTPException, ValidationError) as exc:
        return redirect("/control/broadcast", getattr(exc, "detail", "Check the message fields."), "error")
    return redirect("/control/broadcast", f"Message sent to {n} driver(s).")


@router.get("/control/analytics")
def analytics_page(request: Request, days: int = 30, include_sim: str = "1", db: Session = Depends(get_db), user: User = Depends(control)):
    days = max(1, min(days, 365))
    return render(request, "control/analytics.html", s=analytics.summary(db, days, include_sim == "1"), days=days, include_sim=include_sim)


@router.post("/control/simulation")
def run_simulation(request: Request, scenario: str = Form(...), csrf_token: str = Form(""), db: Session = Depends(get_db),
                   user: User = Depends(control)):
    check_csrf(request, csrf_token)
    try:
        if scenario == "__clear__":
            r = simulation.clear(db, user)
            return redirect("/control", f"Simulation data cleared ({r['incidents_removed']} incidents).")
        r = simulation.run(db, scenario, user)
    except HTTPException as exc:
        return redirect("/control", exc.detail, "error")
    msg = f"Simulation started: {simulation.SCENARIOS[scenario]['label']}"
    if r.get("reference"):
        msg += f" — {r['reference']} ({r['severity']})"
    if "weather_alerts_created" in r:
        msg += f" — {r['weather_alerts_created']} simulated weather alerts"
    return redirect("/control", msg)


@router.post("/control/weather/refresh")
def weather_refresh(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(control)):
    check_csrf(request, csrf_token)
    r = weather.poll_all_routes(db)
    if r["errors"]:
        return redirect("/control", "Weather service unreachable: " + r["errors"][0], "error")
    return redirect("/control", f"Weather checked for all routes — {r['created']} new forecast alert(s).")
