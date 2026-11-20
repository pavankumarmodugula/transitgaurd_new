from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from ..api.auth import RegisterIn, authenticate, register_driver
from ..config import get_settings
from ..database import get_db
from ..security import COOKIE_NAME, check_csrf, client_ip, create_session_token, revoke_token, user_from_token
from ..services.audit import audit
from .common import home_for, redirect, render

router = APIRouter(include_in_schema=False)
settings = get_settings()


@router.get("/")
def root(request: Request, db: Session = Depends(get_db)):
    user = user_from_token(db, request.cookies.get(COOKIE_NAME))
    return redirect(home_for(user) if user else "/login")


@router.get("/login")
def login_page(request: Request, next: str = "", db: Session = Depends(get_db)):
    user = user_from_token(db, request.cookies.get(COOKIE_NAME))
    if user:
        return redirect(home_for(user))
    return render(request, "auth/login.html", next=next if next.startswith("/") and not next.startswith("//") else "")


@router.post("/login")
def login_submit(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form(""),
                 csrf_token: str = Form(""), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    try:
        user = authenticate(db, request, email, password)
    except HTTPException as exc:
        return render(request, "auth/login.html", status_code=exc.status_code, error=exc.detail, email=email, next=next)
    token = create_session_token(db, user, client_ip(request), request.headers.get("user-agent"))
    audit(db, "auth.login", user.id, "user", user.id, {"via": "web"}, request, commit=True)
    dest = next if next.startswith("/") and not next.startswith("//") else home_for(user)
    resp = redirect(dest)
    resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", secure=settings.environment == "production",
                    max_age=settings.access_token_minutes * 60)
    return resp


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    token = request.cookies.get(COOKIE_NAME)
    user = user_from_token(db, token)
    revoke_token(db, token)
    if user:
        audit(db, "auth.logout", user.id, "user", user.id, None, request, commit=True)
    resp = redirect("/login", "You have been signed out.")
    resp.delete_cookie(COOKIE_NAME)
    return resp


@router.get("/register")
def register_page(request: Request):
    return render(request, "auth/register.html", form={})


@router.post("/register")
def register_submit(request: Request, email: str = Form(...), full_name: str = Form(...), password: str = Form(...),
                    password_confirm: str = Form(...), employee_number: str = Form(...), transport_type: str = Form(...),
                    depot: str = Form(""), phone: str = Form(""), privacy_ack: str = Form(""), csrf_token: str = Form(""),
                    db: Session = Depends(get_db)):
    check_csrf(request, csrf_token)
    form = {"email": email, "full_name": full_name, "employee_number": employee_number, "transport_type": transport_type,
            "depot": depot, "phone": phone}
    try:
        if password != password_confirm:
            raise HTTPException(422, "Passwords do not match.")
        if not privacy_ack:
            raise HTTPException(422, "Please confirm you have read the privacy notice.")
        data = RegisterIn(email=email, full_name=full_name, password=password, employee_number=employee_number,
                          transport_type=transport_type, depot=depot or None, phone=phone or None)
        register_driver(db, data, request)
    except ValidationError as exc:
        msg = "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in exc.errors())
        return render(request, "auth/register.html", status_code=422, error=msg, form=form)
    except HTTPException as exc:
        return render(request, "auth/register.html", status_code=exc.status_code, error=exc.detail, form=form)
    return redirect("/login", "Registration received. An administrator must approve your account before you can sign in.")


@router.get("/privacy")
def privacy(request: Request, db: Session = Depends(get_db)):
    request.state.user = user_from_token(db, request.cookies.get(COOKIE_NAME))
    return render(request, "privacy.html")


@router.get("/offline")
def offline(request: Request):
    # Cached by the service worker without any signed-in user, so it never shows stale account details.
    resp = render(request, "offline.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp
