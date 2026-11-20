from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import ROLES, SEVERITIES, AuditLog, Driver, Incident, IncidentCategory, Route, User, UserSession, Vehicle
from ..security import hash_password, require_roles, validate_password_strength
from ..services import weather
from ..services.ai import active_provider
from ..services.audit import audit
from ..services.settings_store import DEFAULTS, get_setting, put_setting
from ..ws import manager
from .auth import user_dict
from .driver import category_dict, route_dict, vehicle_dict

router = APIRouter(prefix="/api/admin", tags=["admin"])
admin_only = require_roles("admin")


# ------------------------------ users
class UserIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    role: str
    password: str = Field(min_length=10, max_length=200)
    phone: str | None = None
    is_active: bool = True
    employee_number: str | None = None
    transport_type: str | None = None
    depot: str | None = None


class UserPatch(BaseModel):
    full_name: str | None = None
    phone: str | None = None
    is_active: bool | None = None
    role: str | None = None
    password: str | None = None
    depot: str | None = None
    transport_type: str | None = None


def create_user(db: Session, data: UserIn, actor: User, request: Request | None) -> User:
    if data.role not in ROLES:
        raise HTTPException(422, "Unknown role")
    validate_password_strength(data.password)
    if db.scalar(select(User).where(User.email == data.email.lower())):
        raise HTTPException(409, "Email already in use")
    u = User(email=data.email.lower(), full_name=data.full_name, phone=data.phone, role=data.role,
             password_hash=hash_password(data.password), is_active=data.is_active)
    db.add(u)
    db.flush()
    if data.role == "driver":
        if not data.employee_number or data.transport_type not in ("bus", "train"):
            raise HTTPException(422, "Drivers need an employee number and transport type (bus/train).")
        if db.scalar(select(Driver).where(Driver.employee_number == data.employee_number)):
            raise HTTPException(409, "Employee number already in use")
        db.add(Driver(user_id=u.id, employee_number=data.employee_number, transport_type=data.transport_type, depot=data.depot))
    audit(db, "admin.user_create", actor.id, "user", u.id, {"role": data.role}, request)
    db.commit()
    db.refresh(u)
    return u


def patch_user(db: Session, uid: int, data: UserPatch, actor: User, request: Request | None) -> User:
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    if "role" in changes and changes["role"] not in ROLES:
        raise HTTPException(422, "Unknown role")
    if u.id == actor.id and (changes.get("is_active") is False or changes.get("role", "admin") != "admin"):
        raise HTTPException(422, "You cannot deactivate or demote your own account.")
    for f in ("full_name", "phone", "is_active", "role"):
        if f in changes:
            setattr(u, f, changes[f])
    if "password" in changes:
        validate_password_strength(changes["password"])
        u.password_hash = hash_password(changes["password"])
        db.execute(update(UserSession).where(UserSession.user_id == u.id).values(revoked=True))
    if changes.get("is_active") is False:
        db.execute(update(UserSession).where(UserSession.user_id == u.id).values(revoked=True))
    if u.driver:
        if "depot" in changes:
            u.driver.depot = changes["depot"]
        if changes.get("transport_type") in ("bus", "train"):
            u.driver.transport_type = changes["transport_type"]
    audit(db, "admin.user_update", actor.id, "user", u.id, {k: ("***" if k == "password" else v) for k, v in changes.items()}, request)
    db.commit()
    return u


@router.get("/users")
def list_users(role: str | None = None, db: Session = Depends(get_db), _: User = Depends(admin_only)):
    q = select(User).order_by(User.role, User.full_name)
    if role:
        q = q.where(User.role == role)
    return [user_dict(u) for u in db.scalars(q)]


@router.post("/users", status_code=201)
def api_create_user(data: UserIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    return user_dict(create_user(db, data, actor, request))


@router.patch("/users/{uid}")
def api_patch_user(uid: int, data: UserPatch, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    return user_dict(patch_user(db, uid, data, actor, request))


@router.post("/users/{uid}/revoke-sessions")
def revoke_sessions(uid: int, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    db.execute(update(UserSession).where(UserSession.user_id == uid).values(revoked=True))
    audit(db, "admin.revoke_sessions", actor.id, "user", uid, None, request)
    db.commit()
    return {"ok": True}


# ------------------------------ vehicles / routes / categories
class VehicleIn(BaseModel):
    fleet_number: str = Field(min_length=1, max_length=40)
    transport_type: str = Field(pattern="^(bus|train)$")
    model: str | None = None
    registration: str | None = None
    depot: str | None = None
    is_active: bool = True


class RouteIn(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=2, max_length=200)
    transport_type: str = Field(pattern="^(bus|train)$")
    description: str | None = None
    waypoints: list[list] = Field(default_factory=list)
    is_active: bool = True


class CategoryIn(BaseModel):
    code: str = Field(pattern="^[a-z0-9_]{2,60}$")
    name: str = Field(min_length=2, max_length=120)
    group: str = "operational"
    transport_type: str = Field(default="all", pattern="^(bus|train|all)$")
    default_severity: str = "medium"
    team: str = "Operations"
    is_sos: bool = False
    guidance: str | None = None
    is_active: bool = True


def validate_waypoints(wps: list[list]) -> list[list]:
    out = []
    for w in wps:
        if len(w) < 2:
            raise HTTPException(422, "Each waypoint needs latitude and longitude")
        lat, lng = float(w[0]), float(w[1])
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise HTTPException(422, "Waypoint out of range")
        out.append([lat, lng, str(w[2]) if len(w) > 2 else ""])
    return out


def upsert(db: Session, model, obj_id: int | None, values: dict, unique_field: str, actor: User, request, label: str):
    existing = db.scalar(select(model).where(getattr(model, unique_field) == values[unique_field]))
    if existing and existing.id != obj_id:
        raise HTTPException(409, f"{label} with that {unique_field.replace('_', ' ')} already exists")
    obj = db.get(model, obj_id) if obj_id else model()
    if obj_id and not obj:
        raise HTTPException(404, f"{label} not found")
    for k, v in values.items():
        setattr(obj, k, v)
    if not obj_id:
        db.add(obj)
    db.flush()
    audit(db, f"admin.{label.lower()}_{'update' if obj_id else 'create'}", actor.id, label.lower(), obj.id, values, request)
    db.commit()
    return obj


@router.get("/vehicles")
def vehicles(db: Session = Depends(get_db), _: User = Depends(admin_only)):
    return [vehicle_dict(v) for v in db.scalars(select(Vehicle).order_by(Vehicle.fleet_number))]


@router.post("/vehicles", status_code=201)
def create_vehicle(data: VehicleIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    return vehicle_dict(upsert(db, Vehicle, None, data.model_dump(), "fleet_number", actor, request, "Vehicle"))


@router.put("/vehicles/{vid}")
def update_vehicle(vid: int, data: VehicleIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    return vehicle_dict(upsert(db, Vehicle, vid, data.model_dump(), "fleet_number", actor, request, "Vehicle"))


@router.get("/routes")
def routes(db: Session = Depends(get_db), _: User = Depends(admin_only)):
    return [route_dict(r) for r in db.scalars(select(Route).order_by(Route.code))]


@router.post("/routes", status_code=201)
def create_route(data: RouteIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    vals = {**data.model_dump(), "waypoints": validate_waypoints(data.waypoints)}
    return route_dict(upsert(db, Route, None, vals, "code", actor, request, "Route"))


@router.put("/routes/{rid}")
def update_route(rid: int, data: RouteIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    vals = {**data.model_dump(), "waypoints": validate_waypoints(data.waypoints)}
    return route_dict(upsert(db, Route, rid, vals, "code", actor, request, "Route"))


@router.get("/categories")
def categories(db: Session = Depends(get_db), _: User = Depends(admin_only)):
    return [category_dict(c) for c in db.scalars(select(IncidentCategory).order_by(IncidentCategory.sort_order, IncidentCategory.name))]


def _check_cat(data: CategoryIn):
    if data.default_severity not in SEVERITIES:
        raise HTTPException(422, "Unknown severity")


@router.post("/categories", status_code=201)
def create_category(data: CategoryIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    _check_cat(data)
    return category_dict(upsert(db, IncidentCategory, None, data.model_dump(), "code", actor, request, "Category"))


@router.put("/categories/{cid}")
def update_category(cid: int, data: CategoryIn, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    _check_cat(data)
    return category_dict(upsert(db, IncidentCategory, cid, data.model_dump(), "code", actor, request, "Category"))


# ------------------------------ settings, audit, reports, system
@router.get("/settings")
def get_settings_all(db: Session = Depends(get_db), _: User = Depends(admin_only)):
    return {k: get_setting(db, k) for k in DEFAULTS}


@router.put("/settings/{key}")
def put_settings(key: str, value: dict, request: Request, db: Session = Depends(get_db), actor: User = Depends(admin_only)):
    if key not in DEFAULTS:
        raise HTTPException(404, "Unknown setting")
    allowed = set(DEFAULTS[key])
    clean = {k: v for k, v in value.items() if k in allowed}
    audit(db, "admin.settings", actor.id, "setting", key, clean, request)
    return put_setting(db, key, {**get_setting(db, key), **clean})


@router.get("/audit")
def audit_log(action: str | None = None, limit: int = 200, db: Session = Depends(get_db), _: User = Depends(admin_only)):
    q = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(min(limit, 1000))
    if action:
        q = q.where(AuditLog.action.ilike(f"{action}%"))
    return [{"id": a.id, "at": a.created_at.isoformat(), "user": a.user.email if a.user else None, "action": a.action,
             "entity": a.entity, "entity_id": a.entity_id, "details": a.details, "ip": a.ip} for a in db.scalars(q)]


def incidents_csv(db: Session, start: date | None, end: date | None, include_simulation: bool) -> str:
    q = select(Incident).order_by(Incident.created_at)
    if start:
        q = q.where(Incident.created_at >= datetime.combine(start, time.min, tzinfo=timezone.utc))
    if end:
        q = q.where(Incident.created_at <= datetime.combine(end, time.max, tzinfo=timezone.utc))
    if not include_simulation:
        q = q.where(Incident.is_simulation.is_(False))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["reference", "created_at", "transport", "category", "severity", "ai_severity", "overridden", "status", "sos",
                "simulation", "vehicle", "route", "driver", "assigned_team", "location", "resolved_at", "minutes_to_resolve",
                "summary", "resolution"])
    for i in db.scalars(q):
        mins = ""
        if i.resolved_at:
            ra = i.resolved_at if i.resolved_at.tzinfo else i.resolved_at.replace(tzinfo=timezone.utc)
            ca = i.created_at if i.created_at.tzinfo else i.created_at.replace(tzinfo=timezone.utc)
            mins = round((ra - ca).total_seconds() / 60, 1)
        w.writerow([i.reference, i.created_at.isoformat(), i.transport_type, i.category.name if i.category else "", i.severity,
                    i.ai_severity, i.severity_overridden, i.status, i.is_sos, i.is_simulation,
                    i.vehicle.fleet_number if i.vehicle else "", i.route.code if i.route else "",
                    i.driver.user.full_name if i.driver else "", i.assigned_team or "", i.location_text or "",
                    i.resolved_at.isoformat() if i.resolved_at else "", mins, (i.ai_summary or "").replace("\n", " "),
                    (i.resolution_details or "").replace("\n", " ")])
    return buf.getvalue()


@router.get("/reports/incidents.csv")
def report_csv(request: Request, start: date | None = None, end: date | None = None, include_simulation: bool = False,
               db: Session = Depends(get_db), actor: User = Depends(require_roles("admin", "control"))):
    data = incidents_csv(db, start, end, include_simulation)
    audit(db, "report.export", actor.id, "report", "incidents.csv", {"start": str(start), "end": str(end)}, request, commit=True)
    return StreamingResponse(iter([data]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="transitguard-incidents-{date.today()}.csv"'})


def system_info(check_storage: bool = False) -> dict:
    from ..config import get_settings
    from ..services.llm import model_for
    from ..services.objectstore import get_store, health_check
    cfg = get_settings()
    try:
        where = get_store().describe()
    except Exception as exc:
        where = f"misconfigured: {exc}"
    info = {"ai_provider": active_provider(), "ai_model": model_for(active_provider()), "weather": weather.status(),
            "websocket_clients": manager.online_count(), "storage_backend": cfg.storage_backend, "storage_where": where,
            "sns_enabled": cfg.sns_enabled, "sns_region": cfg.sns_region, "sos_radius_km": cfg.sos_radius_km,
            "sos_reply_wait_seconds": cfg.sos_reply_wait_seconds}
    if check_storage:
        info["storage_check"] = health_check()
    return info


@router.get("/system")
def system(check_storage: bool = False, _: User = Depends(admin_only)):
    return system_info(check_storage)
