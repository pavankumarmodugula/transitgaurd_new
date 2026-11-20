from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api.driver import ShiftIn, end_shift_for, start_shift_for
from ..api.incidents import collect_files
from ..config import get_settings
from ..database import get_db
from ..models import Incident, IncidentCategory, Notification, Shift, User
from ..security import check_csrf, rate_limiter, web_roles, web_user
from ..services import incidents as svc
from ..services import weather
from ..services.audit import audit
from ..services.settings_store import get_setting
from .common import form_float, redirect, render

router = APIRouter(include_in_schema=False)
settings = get_settings()
driver_only = web_roles("driver")

REPORT_KINDS = {
    "general": {"title": "Report an incident", "groups": None, "intro": "Describe what happened. AI will suggest a category and urgency for the control room."},
    "vehicle": {"title": "Vehicle & infrastructure fault", "groups": ("vehicle_fault", "infrastructure"),
                "intro": "Report a fault with your vehicle or the infrastructure. Do not attempt repairs or bypass any safety system."},
    "passenger": {"title": "Passenger safety", "groups": ("passenger_safety",),
                  "intro": "Report a passenger medical, security or welfare issue. If anyone is in danger, call 999 first."},
}


def _forget_location(db: Session, user: User) -> None:
    """Live position is only kept while on shift with consent."""
    from ..models import DriverLocation
    loc = db.get(DriverLocation, user.id)
    if loc:
        db.delete(loc)
        db.commit()


def categories_for(db: Session, transport: str, groups=None, sos_only: bool = False) -> list[IncidentCategory]:
    q = select(IncidentCategory).where(IncidentCategory.is_active.is_(True), IncidentCategory.transport_type.in_(("all", transport)))
    if groups:
        q = q.where(IncidentCategory.group.in_(groups))
    if sos_only:
        q = q.where(IncidentCategory.is_sos.is_(True))
    return list(db.scalars(q.order_by(IncidentCategory.sort_order, IncidentCategory.name)))


def transport_of(db: Session, user: User) -> str:
    s = svc.current_shift(db, user.driver)
    return s.transport_type if s else (user.driver.transport_type if user.driver else "bus")


@router.get("/driver")
def home(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    shift = svc.current_shift(db, user.driver)
    alerts = weather.active_alerts(db, shift.route_id) if shift else []
    recent = svc.query_incidents(db, user, limit=5)
    notes = list(db.scalars(select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(4)))
    return render(request, "driver/home.html", shift=shift, alerts=alerts, recent=recent, notes=notes)


# ------------------------------ shift
@router.get("/driver/shift")
def shift_page(request: Request, transport_type: str = "", db: Session = Depends(get_db), user: User = Depends(driver_only)):
    tt = transport_type if transport_type in ("bus", "train") else user.driver.transport_type
    vehicles, routes = svc.vehicles_routes_for(db, tt)
    history = list(db.scalars(select(Shift).where(Shift.driver_id == user.driver.id).order_by(Shift.started_at.desc()).limit(20)))
    return render(request, "driver/shift.html", tt=tt, vehicles=vehicles, routes=routes, shift=svc.current_shift(db, user.driver), history=history)


@router.post("/driver/shift")
def shift_start(request: Request, transport_type: str = Form(...), vehicle_id: int = Form(...), route_id: int = Form(...),
                shift_reference: str = Form(""), notes: str = Form(""), csrf_token: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(driver_only)):
    check_csrf(request, csrf_token)
    try:
        start_shift_for(db, user, ShiftIn(transport_type=transport_type, vehicle_id=vehicle_id, route_id=route_id,
                                          shift_reference=shift_reference or None, notes=notes or None), request)
    except (HTTPException, ValidationError) as exc:
        return redirect(f"/driver/shift?transport_type={transport_type}", getattr(exc, "detail", "Invalid shift details"), "error")
    return redirect("/driver", "Shift started. Drive safely.")


@router.post("/driver/shift/end")
def shift_end(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(driver_only)):
    check_csrf(request, csrf_token)
    try:
        end_shift_for(db, user, request)
    except HTTPException as exc:
        return redirect("/driver", exc.detail, "error")
    _forget_location(db, user)
    return redirect("/driver", "Shift ended.")


# ------------------------------ SOS
@router.get("/driver/sos")
def sos_page(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    tt = transport_of(db, user)
    contacts = get_setting(db, "emergency_contacts")["items"]
    control_number = next((c["number"] for c in contacts if "control" in c["name"].lower()), "999")
    return render(request, "driver/sos.html", categories=categories_for(db, tt, sos_only=True), shift=svc.current_shift(db, user.driver),
                  contacts=contacts, control_number=control_number)


@router.post("/driver/sos")
def sos_submit(request: Request, category_code: str = Form(...), note: str = Form(""), latitude: str = Form(""),
               longitude: str = Form(""), is_simulation: str = Form(""), csrf_token: str = Form(""),
               db: Session = Depends(get_db), user: User = Depends(driver_only)):
    check_csrf(request, csrf_token)
    rate_limiter.hit(f"sos:{user.id}", 10)
    cat = svc.category_by_code(db, category_code)
    if not cat or not cat.is_active:
        return redirect("/driver/sos", "Choose an emergency type.", "error")
    text = f"EMERGENCY SOS — {cat.name}." + (f" {note.strip()}" if note.strip() else "")
    inc = svc.create_incident(db, user=user, description=text, source="sos", driver_category=cat.code,
                              latitude=form_float(latitude), longitude=form_float(longitude),
                              is_simulation=bool(is_simulation), is_sos=True, request=request)
    return redirect(f"/driver/sos/{inc.id}")


@router.get("/driver/sos/{incident_id}")
def sos_sent(incident_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    from ..services import sos
    inc = svc.get_incident_for(db, user, incident_id)
    return render(request, "driver/sos_sent.html", inc=inc, contacts=get_setting(db, "emergency_contacts")["items"],
                  log=sos.alert_log(db, inc))


@router.post("/driver/sos/{incident_id}/cancel")
def sos_cancel(incident_id: int, request: Request, note: str = Form(""), csrf_token: str = Form(""),
               db: Session = Depends(get_db), user: User = Depends(driver_only)):
    from ..services import sos
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    try:
        sos.cancel(db, inc, user, note or None, request)
    except HTTPException as exc:
        return redirect(f"/driver/sos/{incident_id}", exc.detail, "error")
    return redirect(f"/driver/sos/{incident_id}", "SOS cancelled. Control has been told you are safe.")


@router.get("/driver/sos-alerts/{incident_id}")
def sos_alert_page(incident_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    from ..models import Incident, SosDispatch, SosResponse
    inc = db.get(Incident, incident_id)
    d = db.scalar(select(SosDispatch).where(SosDispatch.incident_id == incident_id, SosDispatch.recipient_id == user.id)
                  .order_by(SosDispatch.id)) if inc else None
    if not inc or not d:
        raise HTTPException(404, "SOS alert not found")
    mine = db.scalar(select(SosResponse).where(SosResponse.incident_id == incident_id, SosResponse.user_id == user.id)
                     .order_by(SosResponse.id.desc()))
    return render(request, "driver/sos_alert.html", inc=inc, dispatch=d, mine=mine)


@router.post("/driver/sos-alerts/{incident_id}")
def sos_alert_respond(incident_id: int, request: Request, response: str = Form(...), note: str = Form(""),
                      stopped_ack: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
                      user: User = Depends(driver_only)):
    from ..models import Incident
    from ..services import sos
    check_csrf(request, csrf_token)
    if not stopped_ack:
        return redirect(f"/driver/sos-alerts/{incident_id}", "Only respond once you are safely stopped — tick the box to confirm.", "error")
    inc = db.get(Incident, incident_id)
    if not inc:
        raise HTTPException(404, "SOS alert not found")
    try:
        sos.respond(db, inc, user, response, note or None, request)
    except HTTPException as exc:
        return redirect(f"/driver/sos-alerts/{incident_id}", exc.detail, "error")
    return redirect(f"/driver/sos-alerts/{incident_id}", "Thank you — control and the driver have been told." if response == "on_my_way" else "Response recorded.")


# ------------------------------ reporting (form, vehicle fault, passenger safety)
@router.get("/driver/report")
@router.get("/driver/report/{kind}")
def report_page(request: Request, kind: str = "general", prefill: str = "", db: Session = Depends(get_db), user: User = Depends(driver_only)):
    if kind not in REPORT_KINDS:
        kind = "general"
    tt = transport_of(db, user)
    meta = REPORT_KINDS[kind]
    return render(request, "driver/report.html", kind=kind, meta=meta, tt=tt, categories=categories_for(db, tt, meta["groups"]),
                  shift=svc.current_shift(db, user.driver), prefill=prefill[:4000])


@router.post("/driver/report")
async def report_submit(request: Request, description: str = Form(""), category_code: str = Form(""), kind: str = Form("general"),
                        source: str = Form("text"), latitude: str = Form(""), longitude: str = Form(""),
                        location_text: str = Form(""), stopped_ack: str = Form(""), is_simulation: str = Form(""),
                        csrf_token: str = Form(""), files: list[UploadFile] | None = File(None),
                        db: Session = Depends(get_db), user: User = Depends(driver_only)):
    check_csrf(request, csrf_token)
    back = f"/driver/report/{kind}" if kind in REPORT_KINDS else "/driver/report"
    if not stopped_ack:
        return redirect(back, "Please confirm your vehicle is safely stopped before submitting a report.", "error")
    try:
        rate_limiter.hit(f"report:{user.id}", settings.rate_limit_reports)
        inc = svc.create_incident(db, user=user, description=description, source=source if source in ("text", "voice", "image") else "text",
                                  driver_category=category_code or None, latitude=form_float(latitude),
                                  longitude=form_float(longitude), location_text=location_text or None,
                                  files=await collect_files(files), is_simulation=bool(is_simulation), request=request)
    except HTTPException as exc:
        return redirect(back, exc.detail, "error")
    return redirect(f"/driver/incidents/{inc.id}", f"Report {inc.reference} sent to the control room.")


@router.get("/driver/assistant")
def assistant_page(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    from ..services import assistant
    from ..services.llm import active_provider, model_for
    return render(request, "driver/assistant.html", messages=assistant.history(db, user),
                  enabled=get_setting(db, "assistant").get("enabled", True), ai_mode=active_provider() != "rules",
                  provider=active_provider(), model=model_for(active_provider()), usd_to_gbp=settings.usd_to_gbp,
                  shift=svc.current_shift(db, user.driver))


@router.post("/driver/assistant")
def assistant_ask(request: Request, message: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(driver_only)):
    """No-JavaScript fallback for the chat form."""
    from ..services import assistant
    check_csrf(request, csrf_token)
    if not get_setting(db, "assistant").get("enabled", True):
        return redirect("/driver/assistant", "The AI assistant is disabled by your administrator.", "error")
    try:
        rate_limiter.hit(f"assistant:{user.id}", 20)
        reply = assistant.ask(db, user, message)
    except (ValueError, HTTPException) as exc:
        return redirect("/driver/assistant", getattr(exc, "detail", str(exc)), "error")
    audit(db, "assistant.ask", user.id, "assistant", reply.id, {"provider": reply.provider, "emergency": reply.is_emergency}, request, commit=True)
    return redirect("/driver/assistant#bottom")


@router.post("/driver/assistant/clear")
def assistant_clear(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(driver_only)):
    from sqlalchemy import delete
    from ..models import AssistantMessage
    check_csrf(request, csrf_token)
    db.execute(delete(AssistantMessage).where(AssistantMessage.user_id == user.id))
    audit(db, "assistant.clear", user.id, "assistant", None, None, request)
    db.commit()
    return redirect("/driver/assistant", "Conversation cleared.")


@router.get("/driver/procedures")
def procedures_page(request: Request, q: str = "", db: Session = Depends(get_db), user: User = Depends(web_user)):
    from ..models import ApprovedProcedure
    from ..services.procedures import search
    tt = transport_of(db, user) if user.role == "driver" else None
    if q.strip():
        procs = [p for p, _ in search(db, q, tt, k=10, min_score=0.5)]
    else:
        stmt = select(ApprovedProcedure).where(ApprovedProcedure.is_active.is_(True)).order_by(ApprovedProcedure.title)
        if tt:
            stmt = stmt.where(ApprovedProcedure.transport_type.in_(("all", tt)))
        procs = list(db.scalars(stmt))
    return render(request, "driver/procedures.html", procedures=procs, q=q)


@router.get("/driver/procedures/{pid}")
def procedure_detail(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(web_user)):
    from ..models import ApprovedProcedure
    p = db.get(ApprovedProcedure, pid)
    if not p or not p.is_active:
        raise HTTPException(404, "Procedure not found")
    return render(request, "driver/procedure.html", p=p)


@router.get("/driver/voice")
def voice_page(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    tt = transport_of(db, user)
    return render(request, "driver/voice.html", tt=tt, categories=categories_for(db, tt), shift=svc.current_shift(db, user.driver))


# ------------------------------ weather
@router.get("/driver/weather")
def weather_page(request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    shift = svc.current_shift(db, user.driver)
    route_wx, error = None, None
    if shift:
        try:
            route_wx = weather.route_weather(shift.route)
        except weather.WeatherUnavailable:
            error = "The weather service cannot be reached right now. No forecast is shown rather than guessing — follow operator guidance."
    alerts = weather.active_alerts(db, shift.route_id if shift else None)
    verified = list(db.scalars(select(Incident).join(IncidentCategory).where(IncidentCategory.group == "weather")
                               .order_by(Incident.created_at.desc()).limit(10)))
    if shift:
        verified = [i for i in verified if i.route_id == shift.route_id]
    return render(request, "driver/weather.html", shift=shift, route_wx=route_wx, error=error, alerts=alerts, verified=verified)


# ------------------------------ history & detail
@router.get("/driver/incidents")
def history(request: Request, status: str = "", db: Session = Depends(get_db), user: User = Depends(driver_only)):
    incs = svc.query_incidents(db, user, status=status or None, limit=200)
    shifts = list(db.scalars(select(Shift).where(Shift.driver_id == user.driver.id).order_by(Shift.started_at.desc()).limit(20)))
    return render(request, "driver/history.html", incidents=incs, shifts=shifts, status=status)


@router.get("/driver/incidents/{incident_id}")
def incident_detail(incident_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(driver_only)):
    inc = svc.get_incident_for(db, user, incident_id)
    return render(request, "driver/incident.html", inc=inc)


@router.post("/driver/incidents/{incident_id}/update")
def incident_update(incident_id: int, request: Request, note: str = Form(...), csrf_token: str = Form(""),
                    db: Session = Depends(get_db), user: User = Depends(driver_only)):
    check_csrf(request, csrf_token)
    inc = svc.get_incident_for(db, user, incident_id)
    try:
        svc.add_driver_update(db, inc, user, note, request)
    except HTTPException as exc:
        return redirect(f"/driver/incidents/{incident_id}", exc.detail, "error")
    return redirect(f"/driver/incidents/{incident_id}", "Update sent to the control room.")


# ------------------------------ notifications (all roles) & privacy
@router.get("/notifications")
def notifications(request: Request, db: Session = Depends(get_db), user: User = Depends(web_user)):
    rows = list(db.scalars(select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(200)))
    return render(request, "notifications.html", notifications=rows)


@router.post("/notifications/read-all")
def notifications_read_all(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db), user: User = Depends(web_user)):
    from datetime import datetime, timezone
    check_csrf(request, csrf_token)
    for n in db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))):
        n.read_at = datetime.now(timezone.utc)
    db.commit()
    return redirect("/notifications", "All notifications marked as read.")


@router.get("/account")
def account(request: Request, user: User = Depends(web_user)):
    return render(request, "account.html")


@router.post("/account/location-consent")
def location_consent(request: Request, consent: str = Form(""), csrf_token: str = Form(""), db: Session = Depends(get_db),
                     user: User = Depends(web_user)):
    check_csrf(request, csrf_token)
    user.location_consent = bool(consent)
    if not user.location_consent:
        _forget_location(db, user)
    audit(db, "privacy.location_consent", user.id, "user", user.id, {"consent": user.location_consent}, request)
    db.merge(user)
    db.commit()
    return redirect("/account", "Location sharing " + ("enabled." if user.location_consent else "disabled. Your position will not be stored."))
