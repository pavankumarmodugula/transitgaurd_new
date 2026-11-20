from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..api.admin import (CategoryIn, RouteIn, UserIn, UserPatch, VehicleIn, create_user, incidents_csv, patch_user, system_info,
                         upsert, validate_waypoints)
from ..database import get_db
from ..models import ACTIVE_STATUSES, ROLES, SEVERITIES, AuditLog, Incident, IncidentCategory, Route, User, UserSession, Vehicle
from ..security import check_csrf, web_roles
from ..services import analytics
from ..services.audit import audit
from ..services.settings_store import DEFAULTS, get_setting, put_setting
from .common import redirect, render

router = APIRouter(include_in_schema=False)
admin = web_roles("admin")

GROUPS = ("emergency", "vehicle_fault", "infrastructure", "passenger_safety", "weather", "route", "operational")


def _err(exc) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in exc.errors())
    return getattr(exc, "detail", str(exc))


@router.post("/admin/storage/test")
def storage_test(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(admin)):
    from ..services.objectstore import health_check
    from ..services.records import archive_audit_day, flush_gps
    check_csrf(request, csrf_token)
    hc = health_check()
    if not hc.get("ok"):
        return redirect("/admin", f"Storage test FAILED: {hc.get('error')}", "error")
    n = flush_gps(db)
    from datetime import date
    archive_audit_day(db, date.today())
    audit(db, "admin.storage_test", user.id, "storage", None, hc, request, commit=True)
    return redirect("/admin", f"Storage OK ({hc['where']}). Archived {n} GPS ping(s) and today's audit log.")


@router.get("/admin")
def dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(admin)):
    pending = list(db.scalars(select(User).where(User.is_active.is_(False), User.role == "driver")))
    stats = {
        "users": db.scalar(select(func.count(User.id))), "drivers": db.scalar(select(func.count(User.id)).where(User.role == "driver")),
        "vehicles": db.scalar(select(func.count(Vehicle.id))), "routes": db.scalar(select(func.count(Route.id))),
        "active_incidents": db.scalar(select(func.count(Incident.id)).where(Incident.status.in_(ACTIVE_STATUSES))),
        "sessions": db.scalar(select(func.count(UserSession.jti)).where(UserSession.revoked.is_(False))),
    }
    recent = list(db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(12)))
    return render(request, "admin/dashboard.html", pending=pending, stats=stats, recent=recent, system=system_info(),
                  summary=analytics.summary(db, 7))


# ------------------------------ users
@router.get("/admin/users")
def users(request: Request, role: str = "", db: Session = Depends(get_db), user: User = Depends(admin)):
    q = select(User).order_by(User.role, User.full_name)
    if role in ROLES:
        q = q.where(User.role == role)
    return render(request, "admin/users.html", users=list(db.scalars(q)), role=role, roles=ROLES)


@router.post("/admin/users")
def user_create(request: Request, email: str = Form(...), full_name: str = Form(...), role: str = Form(...), password: str = Form(...),
                phone: str = Form(""), employee_number: str = Form(""), transport_type: str = Form(""), depot: str = Form(""),
                csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(admin)):
    check_csrf(request, csrf_token)
    try:
        create_user(db, UserIn(email=email, full_name=full_name, role=role, password=password, phone=phone or None,
                               employee_number=employee_number or None, transport_type=transport_type or None, depot=depot or None),
                    user, request)
    except (HTTPException, ValidationError) as exc:
        db.rollback()
        return redirect("/admin/users", _err(exc), "error")
    return redirect("/admin/users", f"User {email} created.")


@router.post("/admin/users/{uid}")
def user_update(uid: int, request: Request, action: str = Form(...), password: str = Form(""), role: str = Form(""),
                csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(admin)):
    check_csrf(request, csrf_token)
    patch = {"activate": UserPatch(is_active=True), "deactivate": UserPatch(is_active=False)}.get(action)
    try:
        if action == "password":
            patch = UserPatch(password=password)
        elif action == "role":
            patch = UserPatch(role=role)
        if patch is None:
            raise HTTPException(422, "Unknown action")
        patch_user(db, uid, patch, user, request)
    except (HTTPException, ValidationError) as exc:
        return redirect("/admin/users", _err(exc), "error")
    return redirect("/admin/users", "User updated.")


# ------------------------------ vehicles / routes / categories
@router.get("/admin/vehicles")
def vehicles(request: Request, edit: int = 0, db: Session = Depends(get_db), user: User = Depends(admin)):
    return render(request, "admin/vehicles.html", vehicles=list(db.scalars(select(Vehicle).order_by(Vehicle.transport_type, Vehicle.fleet_number))),
                  editing=db.get(Vehicle, edit) if edit else None)


@router.post("/admin/vehicles")
def vehicle_save(request: Request, vid: str = Form(""), fleet_number: str = Form(...), transport_type: str = Form(...),
                 model: str = Form(""), registration: str = Form(""), depot: str = Form(""), is_active: str = Form(""),
                 csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(admin)):
    check_csrf(request, csrf_token)
    try:
        data = VehicleIn(fleet_number=fleet_number, transport_type=transport_type, model=model or None,
                         registration=registration or None, depot=depot or None, is_active=bool(is_active))
        upsert(db, Vehicle, int(vid) if vid else None, data.model_dump(), "fleet_number", user, request, "Vehicle")
    except (HTTPException, ValidationError) as exc:
        return redirect("/admin/vehicles", _err(exc), "error")
    return redirect("/admin/vehicles", f"Vehicle {fleet_number} saved.")


def parse_waypoints(text: str) -> list[list]:
    out = []
    for line in text.strip().splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(",", 2)]
        if len(parts) < 2:
            raise HTTPException(422, f"Waypoint line needs 'lat, lng, name': {line}")
        try:
            out.append([float(parts[0]), float(parts[1]), parts[2] if len(parts) > 2 else ""])
        except ValueError:
            raise HTTPException(422, f"Invalid coordinates: {line}")
    return validate_waypoints(out)


@router.get("/admin/routes")
def routes(request: Request, edit: int = 0, db: Session = Depends(get_db), user: User = Depends(admin)):
    return render(request, "admin/routes.html", routes=list(db.scalars(select(Route).order_by(Route.transport_type, Route.code))),
                  editing=db.get(Route, edit) if edit else None)


@router.post("/admin/routes")
def route_save(request: Request, rid: str = Form(""), code: str = Form(...), name: str = Form(...), transport_type: str = Form(...),
               description: str = Form(""), waypoints: str = Form(""), is_active: str = Form(""), csrf_token: str = Form(""),
               db: Session = Depends(get_db), user: User = Depends(admin)):
    check_csrf(request, csrf_token)
    try:
        wps = parse_waypoints(waypoints)
        data = RouteIn(code=code, name=name, transport_type=transport_type, description=description or None, waypoints=wps,
                       is_active=bool(is_active))
        upsert(db, Route, int(rid) if rid else None, data.model_dump(), "code", user, request, "Route")
    except (HTTPException, ValidationError) as exc:
        return redirect("/admin/routes" + (f"?edit={rid}" if rid else ""), _err(exc), "error")
    return redirect("/admin/routes", f"Route {code} saved.")


@router.get("/admin/categories")
def categories(request: Request, edit: int = 0, db: Session = Depends(get_db), user: User = Depends(admin)):
    return render(request, "admin/categories.html", categories=list(db.scalars(select(IncidentCategory).order_by(IncidentCategory.group, IncidentCategory.name))),
                  editing=db.get(IncidentCategory, edit) if edit else None, groups=GROUPS, severities=SEVERITIES,
                  teams=get_setting(db, "teams")["items"])


@router.post("/admin/categories")
def category_save(request: Request, cid: str = Form(""), code: str = Form(...), name: str = Form(...), group: str = Form(...),
                  transport_type: str = Form("all"), default_severity: str = Form("medium"), team: str = Form("Operations"),
                  is_sos: str = Form(""), guidance: str = Form(""), is_active: str = Form(""), csrf_token: str = Form(""),
                  db: Session = Depends(get_db), user: User = Depends(admin)):
    check_csrf(request, csrf_token)
    try:
        if default_severity not in SEVERITIES or group not in GROUPS:
            raise HTTPException(422, "Invalid severity or group")
        data = CategoryIn(code=code, name=name, group=group, transport_type=transport_type, default_severity=default_severity,
                          team=team, is_sos=bool(is_sos), guidance=guidance or None, is_active=bool(is_active))
        upsert(db, IncidentCategory, int(cid) if cid else None, data.model_dump(), "code", user, request, "Category")
    except (HTTPException, ValidationError) as exc:
        return redirect("/admin/categories", _err(exc), "error")
    return redirect("/admin/categories", f"Category {name} saved.")


# ------------------------------ AI usage & cost
@router.get("/admin/ai-usage")
def ai_usage(request: Request, days: int = 30, drivers: int = 50, per_day: int = 20, db: Session = Depends(get_db),
             user: User = Depends(admin)):
    from datetime import datetime, timedelta, timezone
    from ..config import get_settings
    from ..models import AIUsage
    from ..services.llm import active_provider, model_for, price
    cfg = get_settings()
    days = max(1, min(days, 365))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = list(db.scalars(select(AIUsage).where(AIUsage.created_at >= since)))
    groups: dict = {}
    for r in rows:
        g = groups.setdefault((r.provider, r.model, r.purpose), {"calls": 0, "failed": 0, "in": 0, "out": 0, "usd": 0.0})
        g["calls"] += 1
        g["failed"] += 0 if r.ok else 1
        g["in"] += r.input_tokens
        g["out"] += r.output_tokens
        g["usd"] += r.cost_usd
    ok_assistant = [r for r in rows if r.ok and r.purpose == "assistant"]
    avg_q = (sum(r.cost_usd for r in ok_assistant) / len(ok_assistant)) if ok_assistant else None
    prov = active_provider()
    pin, pout = price(prov)
    est_q = (1000 * pin + 150 * pout) / 1e6  # the cost document's assumption: 1,000 in / 150 out tokens per question
    per_q = avg_q if avg_q is not None else est_q
    projection = {"drivers": drivers, "per_day": per_day, "questions": drivers * per_day * 30,
                  "usd": drivers * per_day * 30 * per_q}
    total_usd = sum(r.cost_usd for r in rows)
    return render(request, "admin/ai_usage.html", groups=groups, total_usd=total_usd, rate=cfg.usd_to_gbp, days=days,
                  calls=len(rows), avg_q=avg_q, est_q=est_q, provider=prov, model=model_for(prov), pin=pin, pout=pout,
                  projection=projection, cfg=cfg)


# ------------------------------ approved procedures
@router.get("/admin/procedures")
def procedures_admin(request: Request, edit: int = 0, db: Session = Depends(get_db), user: User = Depends(admin)):
    from ..models import ApprovedProcedure
    return render(request, "admin/procedures.html", procedures=list(db.scalars(select(ApprovedProcedure).order_by(ApprovedProcedure.title))),
                  editing=db.get(ApprovedProcedure, edit) if edit else None)


@router.post("/admin/procedures")
def procedure_save(request: Request, pid: str = Form(""), code: str = Form(...), title: str = Form(...), body: str = Form(...),
                   keywords: str = Form(""), transport_type: str = Form("all"), version: str = Form("1.0"),
                   approved_by: str = Form(""), is_active: str = Form(""), csrf_token: str = Form(""),
                   db: Session = Depends(get_db), user: User = Depends(admin)):
    import re as _re
    from ..models import ApprovedProcedure
    check_csrf(request, csrf_token)
    if not _re.fullmatch(r"[a-z0-9_]{2,60}", code) or transport_type not in ("all", "bus", "train") or len(body.strip()) < 10:
        return redirect("/admin/procedures", "Check the code (lowercase_with_underscores), transport type and procedure text.", "error")
    clash = db.scalar(select(ApprovedProcedure).where(ApprovedProcedure.code == code))
    p = db.get(ApprovedProcedure, int(pid)) if pid else ApprovedProcedure()
    if clash and clash.id != p.id:
        return redirect("/admin/procedures", "A procedure with that code already exists.", "error")
    for k, v in dict(code=code, title=title.strip()[:200], body=body.strip(), keywords=keywords.strip(), transport_type=transport_type,
                     version=version.strip()[:20] or "1.0", approved_by=approved_by.strip()[:120] or None, is_active=bool(is_active)).items():
        setattr(p, k, v)
    if not pid:
        db.add(p)
    db.flush()
    audit(db, "admin.procedure_" + ("update" if pid else "create"), user.id, "procedure", p.id, {"code": code, "version": p.version}, request)
    db.commit()
    return redirect("/admin/procedures", f"Procedure '{p.title}' saved.")


# ------------------------------ settings
@router.get("/admin/settings")
def settings_page(request: Request, db: Session = Depends(get_db), user: User = Depends(admin)):
    return render(request, "admin/settings.html", s={k: get_setting(db, k) for k in DEFAULTS}, severities=SEVERITIES)


@router.post("/admin/settings/notifications")
async def settings_notifications(request: Request, db: Session = Depends(get_db), user: User = Depends(admin)):
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    value = {"email_enabled": bool(form.get("email_enabled")),
             "email_on_severities": [s for s in SEVERITIES if form.get(f"sev_{s}")],
             "extra_email_recipients": [e.strip() for e in str(form.get("extra_email_recipients", "")).split(",") if "@" in e],
             "notify_drivers_weather": bool(form.get("notify_drivers_weather")),
             "weather_min_severity": form.get("weather_min_severity") if form.get("weather_min_severity") in SEVERITIES else "medium",
             "notify_control_on_new_incident": True}
    put_setting(db, "notifications", value)
    audit(db, "admin.settings", user.id, "setting", "notifications", value, request, commit=True)
    return redirect("/admin/settings", "Notification settings saved.")


@router.post("/admin/settings/lists")
async def settings_lists(request: Request, db: Session = Depends(get_db), user: User = Depends(admin)):
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    teams = [t.strip() for t in str(form.get("teams", "")).splitlines() if t.strip()]
    contacts = []
    for line in str(form.get("contacts", "")).splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[0] and parts[1]:
            contacts.append({"name": parts[0], "number": parts[1], "note": parts[2] if len(parts) > 2 else ""})
    if not teams or not contacts:
        return redirect("/admin/settings", "Teams and emergency contacts cannot be empty.", "error")
    put_setting(db, "teams", {"items": teams})
    put_setting(db, "emergency_contacts", {"items": contacts})
    put_setting(db, "simulation", {"enabled": bool(form.get("simulation_enabled"))})
    put_setting(db, "assistant", {"enabled": bool(form.get("assistant_enabled"))})
    try:
        ret = {k: max(1, int(form.get(k, DEFAULTS["retention"][k]))) for k in DEFAULTS["retention"]}
    except ValueError:
        return redirect("/admin/settings", "Retention periods must be whole numbers of days.", "error")
    put_setting(db, "retention", ret)
    audit(db, "admin.settings", user.id, "setting", "lists", {"teams": len(teams), "contacts": len(contacts)}, request, commit=True)
    return redirect("/admin/settings", "Settings saved.")


# ------------------------------ audit & reports
@router.get("/admin/audit")
def audit_page(request: Request, action: str = "", db: Session = Depends(get_db), user: User = Depends(admin)):
    q = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(300)
    if action:
        q = q.where(AuditLog.action.ilike(f"{action}%"))
    return render(request, "admin/audit.html", logs=list(db.scalars(q)), action=action)


@router.get("/admin/reports")
def reports(request: Request, days: int = 30, db: Session = Depends(get_db), user: User = Depends(admin)):
    return render(request, "admin/reports.html", s=analytics.summary(db, max(1, min(days, 365)), False), days=days,
                  today=date.today().isoformat())


@router.get("/admin/reports/download")
def report_download(request: Request, start: str = "", end: str = "", include_sim: str = "", db: Session = Depends(get_db),
                    user: User = Depends(admin)):
    try:
        s = date.fromisoformat(start) if start else None
        e = date.fromisoformat(end) if end else None
    except ValueError:
        return redirect("/admin/reports", "Invalid date.", "error")
    data = incidents_csv(db, s, e, bool(include_sim))
    audit(db, "report.export", user.id, "report", "incidents.csv", {"start": start, "end": end}, request, commit=True)
    return Response(data, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="transitguard-incidents-{date.today()}.csv"'})
