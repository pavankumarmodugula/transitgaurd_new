from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import AssistantMessage, Driver, Incident, Notification, Shift, User
from ..security import (client_ip, create_session_token, get_current_user, hash_password, rate_limiter, revoke_token,
                        token_from_request, validate_password_strength, verify_password)
from ..services.audit import audit
from ..services.incidents import incident_dict

router = APIRouter(prefix="/api/auth", tags=["auth"])
settings = get_settings()


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class RegisterIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    password: str = Field(min_length=10, max_length=200)
    employee_number: str = Field(min_length=2, max_length=40)
    transport_type: str = Field(pattern="^(bus|train)$")
    depot: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=40)


def user_dict(u: User) -> dict:
    d = {"id": u.id, "email": u.email, "full_name": u.full_name, "role": u.role, "is_active": u.is_active,
         "phone": u.phone, "location_consent": u.location_consent,
         "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None}
    if u.driver:
        d["driver"] = {"id": u.driver.id, "employee_number": u.driver.employee_number,
                       "transport_type": u.driver.transport_type, "depot": u.driver.depot}
    return d


def authenticate(db: Session, request: Request, email: str, password: str) -> User:
    rate_limiter.hit(f"login:{client_ip(request)}", settings.rate_limit_login)
    user = db.scalar(select(User).where(User.email == email.lower().strip()))
    if not user or not verify_password(password, user.password_hash):
        audit(db, "auth.login_failed", user.id if user else None, "user", None, {"email": email}, request, commit=True)
        raise HTTPException(401, "Incorrect email or password.")
    if not user.is_active:
        raise HTTPException(403, "Your account is not active yet. An administrator must approve it.")
    return user


def register_driver(db: Session, data: RegisterIn, request: Request) -> User:
    rate_limiter.hit(f"register:{client_ip(request)}", 5)
    validate_password_strength(data.password)
    email = data.email.lower().strip()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "An account with this email already exists.")
    if db.scalar(select(Driver).where(Driver.employee_number == data.employee_number)):
        raise HTTPException(409, "That employee number is already registered.")
    user = User(email=email, full_name=data.full_name.strip(), phone=data.phone, password_hash=hash_password(data.password),
                role="driver", is_active=False)
    db.add(user)
    db.flush()
    db.add(Driver(user_id=user.id, employee_number=data.employee_number.strip(), transport_type=data.transport_type, depot=data.depot))
    audit(db, "auth.register", user.id, "user", user.id, {"pending_approval": True}, request)
    db.commit()
    return user


@router.post("/login")
def login(data: LoginIn, request: Request, db: Session = Depends(get_db)):
    user = authenticate(db, request, data.email, data.password)
    token = create_session_token(db, user, client_ip(request), request.headers.get("user-agent"))
    audit(db, "auth.login", user.id, "user", user.id, {"via": "api"}, request, commit=True)
    return {"access_token": token, "token_type": "bearer", "expires_in_minutes": settings.access_token_minutes, "user": user_dict(user)}


@router.post("/register", status_code=201)
def register(data: RegisterIn, request: Request, db: Session = Depends(get_db)):
    user = register_driver(db, data, request)
    return {"message": "Registration received. An administrator must approve your account before you can sign in.", "user_id": user.id}


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    token, _ = token_from_request(request)
    revoke_token(db, token)
    audit(db, "auth.logout", user.id, "user", user.id, None, request, commit=True)
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return user_dict(user)


class ConsentIn(BaseModel):
    location_consent: bool


@router.post("/me/location-consent")
def set_location_consent(data: ConsentIn, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    user.location_consent = data.location_consent
    audit(db, "privacy.location_consent", user.id, "user", user.id, {"consent": data.location_consent}, request)
    db.commit()
    return {"location_consent": user.location_consent}


@router.get("/me/export")
def export_my_data(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """UK GDPR subject-access export of the signed-in user's own data."""
    out = {"user": user_dict(user), "notifications": [], "incidents": [], "shifts": []}
    out["notifications"] = [{"title": n.title, "body": n.body, "created_at": n.created_at.isoformat()}
                            for n in db.scalars(select(Notification).where(Notification.user_id == user.id))]
    if user.driver:
        out["incidents"] = [incident_dict(i, detail=True) for i in db.scalars(select(Incident).where(Incident.driver_id == user.driver.id))]
        out["shifts"] = [{"started_at": s.started_at.isoformat(), "ended_at": s.ended_at.isoformat() if s.ended_at else None,
                          "vehicle": s.vehicle.fleet_number, "route": s.route.code}
                         for s in db.scalars(select(Shift).where(Shift.driver_id == user.driver.id))]
    out["assistant_conversation"] = [{"role": m.role, "content": m.content, "created_at": m.created_at.isoformat()}
                                     for m in db.scalars(select(AssistantMessage).where(AssistantMessage.user_id == user.id))]
    audit(db, "privacy.export", user.id, "user", user.id, None, commit=True)
    return out
