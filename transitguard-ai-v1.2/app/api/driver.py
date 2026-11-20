from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import IncidentCategory, Route, Shift, User, Vehicle
from ..security import get_current_user, require_roles
from ..services.audit import audit
from ..services.incidents import current_shift, vehicles_routes_for
from ..services.settings_store import get_setting

router = APIRouter(prefix="/api", tags=["driver"])


def vehicle_dict(v: Vehicle) -> dict:
    return {"id": v.id, "fleet_number": v.fleet_number, "transport_type": v.transport_type, "model": v.model,
            "registration": v.registration, "depot": v.depot, "is_active": v.is_active}


def route_dict(r: Route) -> dict:
    return {"id": r.id, "code": r.code, "name": r.name, "transport_type": r.transport_type, "description": r.description,
            "waypoints": r.waypoints, "is_active": r.is_active}


def category_dict(c: IncidentCategory) -> dict:
    return {"id": c.id, "code": c.code, "name": c.name, "group": c.group, "transport_type": c.transport_type,
            "default_severity": c.default_severity, "team": c.team, "is_sos": c.is_sos, "guidance": c.guidance,
            "is_active": c.is_active}


def shift_dict(s: Shift | None) -> dict | None:
    if not s:
        return None
    return {"id": s.id, "transport_type": s.transport_type, "vehicle": vehicle_dict(s.vehicle), "route": route_dict(s.route),
            "shift_reference": s.shift_reference, "notes": s.notes, "started_at": s.started_at.isoformat(),
            "ended_at": s.ended_at.isoformat() if s.ended_at else None}


@router.get("/reference/vehicles")
def list_vehicles(transport_type: str | None = None, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return [vehicle_dict(v) for v in vehicles_routes_for(db, transport_type)[0]]


@router.get("/reference/routes")
def list_routes(transport_type: str | None = None, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return [route_dict(r) for r in vehicles_routes_for(db, transport_type)[1]]


@router.get("/reference/categories")
def list_categories(transport_type: str | None = None, db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    q = select(IncidentCategory).where(IncidentCategory.is_active.is_(True)).order_by(IncidentCategory.sort_order, IncidentCategory.name)
    if transport_type:
        q = q.where(IncidentCategory.transport_type.in_(("all", transport_type)))
    return [category_dict(c) for c in db.scalars(q)]


@router.get("/reference/emergency-contacts")
def emergency_contacts(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return get_setting(db, "emergency_contacts")["items"]


class ShiftIn(BaseModel):
    transport_type: str = Field(pattern="^(bus|train)$")
    vehicle_id: int
    route_id: int
    shift_reference: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=1000)


def start_shift_for(db: Session, user: User, data: ShiftIn, request: Request | None) -> Shift:
    if not user.driver:
        raise HTTPException(403, "Only drivers can start shifts.")
    if current_shift(db, user.driver):
        raise HTTPException(409, "You already have an active shift. End it first.")
    v, r = db.get(Vehicle, data.vehicle_id), db.get(Route, data.route_id)
    if not v or not v.is_active or v.transport_type != data.transport_type:
        raise HTTPException(422, "Choose an active vehicle of the selected transport type.")
    if not r or not r.is_active or r.transport_type != data.transport_type:
        raise HTTPException(422, "Choose an active route of the selected transport type.")
    s = Shift(driver_id=user.driver.id, vehicle_id=v.id, route_id=r.id, transport_type=data.transport_type,
              shift_reference=data.shift_reference, notes=data.notes)
    db.add(s)
    db.flush()
    audit(db, "shift.start", user.id, "shift", s.id, {"vehicle": v.fleet_number, "route": r.code}, request)
    db.commit()
    db.refresh(s)
    return s


def end_shift_for(db: Session, user: User, request: Request | None) -> Shift:
    s = current_shift(db, user.driver)
    if not s:
        raise HTTPException(404, "No active shift.")
    s.ended_at = datetime.now(timezone.utc)
    audit(db, "shift.end", user.id, "shift", s.id, None, request)
    db.commit()
    return s


@router.post("/shifts/start", status_code=201)
def start_shift(data: ShiftIn, request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    return shift_dict(start_shift_for(db, user, data, request))


@router.post("/shifts/end")
def end_shift(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    return shift_dict(end_shift_for(db, user, request))


@router.get("/shifts/current")
def get_current(db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    return shift_dict(current_shift(db, user.driver))


@router.get("/shifts")
def shift_history(db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    return [shift_dict(s) for s in db.scalars(select(Shift).where(Shift.driver_id == user.driver.id).order_by(Shift.started_at.desc()).limit(100))]


@router.get("/control/active-shifts")
def active_shifts(db: Session = Depends(get_db), _: User = Depends(require_roles("control", "admin"))):
    rows = db.scalars(select(Shift).where(Shift.ended_at.is_(None)).order_by(Shift.started_at.desc()))
    return [{**shift_dict(s), "driver": s.driver.user.full_name, "driver_user_id": s.driver.user_id} for s in rows]


@router.get("/control/operators")
def operators(db: Session = Depends(get_db), _: User = Depends(require_roles("control", "admin"))):
    rows = db.scalars(select(User).where(User.role.in_(("control", "admin")), User.is_active.is_(True)).order_by(User.full_name))
    return [{"id": u.id, "full_name": u.full_name, "role": u.role} for u in rows]


@router.get("/control/teams")
def teams(db: Session = Depends(get_db), _: User = Depends(require_roles("control", "admin"))):
    return get_setting(db, "teams")["items"]
