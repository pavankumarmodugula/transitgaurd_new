from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import IncidentAttachment, User
from ..security import get_current_user, rate_limiter, require_roles  # noqa: F401
from ..services import incidents as svc
from ..services.ai import TranscriptionUnavailable, transcribe_audio
from ..services.audit import audit
from ..services.storage import load_decrypted, read_validated

router = APIRouter(prefix="/api", tags=["incidents"])
settings = get_settings()


async def collect_files(files: list[UploadFile] | None) -> list[tuple[bytes, str, str, str]]:
    out = []
    for f in (files or [])[:5]:
        if not f or not f.filename:
            continue
        data, ctype, kind = await read_validated(f)
        out.append((data, ctype, kind, f.filename))
    return out


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


@router.post("/incidents/analyze")
async def analyze(request: Request, text: str = Form(""), transport_type: str = Form("bus"), category_code: str = Form(""),
                  files: list[UploadFile] | None = File(None), db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """Preview the AI assessment before the driver confirms submission (used by the voice flow)."""
    rate_limiter.hit(f"analyze:{user.id}", settings.rate_limit_reports)
    if transport_type not in ("bus", "train"):
        raise HTTPException(422, "transport_type must be bus or train")
    imgs = [(d, ct) for d, ct, k, _ in await collect_files(files) if k == "image"]
    return svc.preview_analysis(db, text, transport_type, imgs, category_code or None)


@router.post("/incidents", status_code=201)
async def create(request: Request, description: str = Form(""), transport_type: str = Form(""), source: str = Form("text"),
                 category_code: str = Form(""), latitude: str = Form(""), longitude: str = Form(""), location_text: str = Form(""),
                 is_simulation: bool = Form(False), files: list[UploadFile] | None = File(None),
                 db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    rate_limiter.hit(f"report:{user.id}", settings.rate_limit_reports)
    if source not in ("text", "voice", "image"):
        source = "text"
    inc = svc.create_incident(db, user=user, description=description, transport_type=transport_type or None, source=source,
                              driver_category=category_code or None, latitude=_float(latitude), longitude=_float(longitude),
                              location_text=location_text or None, files=await collect_files(files),
                              is_simulation=is_simulation, request=request)
    return svc.incident_dict(inc, detail=True)


class SOSIn(BaseModel):
    category_code: str = Field(min_length=2, max_length=60)
    note: str | None = Field(default=None, max_length=1000)
    latitude: float | None = None
    longitude: float | None = None
    is_simulation: bool = False


@router.post("/incidents/sos", status_code=201)
def sos(data: SOSIn, request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    rate_limiter.hit(f"sos:{user.id}", 10)
    cat = svc.category_by_code(db, data.category_code)
    if not cat or not cat.is_active:
        raise HTTPException(422, "Unknown emergency category")
    text = f"EMERGENCY SOS — {cat.name}." + (f" {data.note}" if data.note else "")
    inc = svc.create_incident(db, user=user, description=text, source="sos", driver_category=cat.code, latitude=data.latitude,
                              longitude=data.longitude, is_simulation=data.is_simulation, is_sos=True, request=request)
    return svc.incident_dict(inc, detail=True)


@router.get("/incidents")
def list_incidents(severity: str | None = None, status: str | None = None, vehicle_id: int | None = None,
                   route_id: int | None = None, category_id: int | None = None, transport_type: str | None = None,
                   active_only: bool = False, q: str | None = None, simulation: str | None = None, limit: int = 200,
                   db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = svc.query_incidents(db, user, severity=severity, status=status, vehicle_id=vehicle_id, route_id=route_id,
                               category_id=category_id, transport_type=transport_type, active_only=active_only, q=q,
                               simulation=simulation, limit=limit)
    return [svc.incident_dict(i) for i in rows]


@router.get("/incidents/{incident_id}")
def get_incident(incident_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return svc.incident_dict(svc.get_incident_for(db, user, incident_id), detail=True)


class StatusIn(BaseModel):
    status: str
    note: str | None = Field(default=None, max_length=2000)
    resolution_details: str | None = Field(default=None, max_length=4000)


@router.patch("/incidents/{incident_id}/status")
def update_status(incident_id: int, data: StatusIn, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("control", "admin"))):
    inc = svc.get_incident_for(db, user, incident_id)
    return svc.incident_dict(svc.change_status(db, inc, user, data.status, data.note, data.resolution_details, request), detail=True)


class AssignIn(BaseModel):
    team: str = Field(min_length=2, max_length=80)
    operator_id: int | None = None
    notes: str | None = Field(default=None, max_length=2000)


@router.post("/incidents/{incident_id}/assign")
def assign(incident_id: int, data: AssignIn, request: Request, db: Session = Depends(get_db),
           user: User = Depends(require_roles("control", "admin"))):
    inc = svc.get_incident_for(db, user, incident_id)
    return svc.incident_dict(svc.assign(db, inc, user, data.team, data.operator_id, data.notes, request), detail=True)


class OverrideIn(BaseModel):
    category_code: str | None = None
    severity: str | None = None
    reason: str = Field(min_length=3, max_length=1000)


@router.post("/incidents/{incident_id}/override")
def override(incident_id: int, data: OverrideIn, request: Request, db: Session = Depends(get_db),
             user: User = Depends(require_roles("control", "admin"))):
    inc = svc.get_incident_for(db, user, incident_id)
    return svc.incident_dict(svc.override(db, inc, user, data.category_code, data.severity, data.reason, request), detail=True)


class MessageIn(BaseModel):
    title: str = Field(default="Instruction", max_length=200)
    body: str = Field(min_length=1, max_length=2000)


@router.post("/incidents/{incident_id}/message")
def message(incident_id: int, data: MessageIn, request: Request, db: Session = Depends(get_db),
            user: User = Depends(require_roles("control", "admin"))):
    inc = svc.get_incident_for(db, user, incident_id)
    svc.message_driver(db, inc, user, data.title, data.body, request)
    return {"ok": True}


class UpdateIn(BaseModel):
    note: str = Field(min_length=1, max_length=2000)


@router.post("/incidents/{incident_id}/updates")
def driver_update(incident_id: int, data: UpdateIn, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("driver"))):
    inc = svc.get_incident_for(db, user, incident_id)
    svc.add_driver_update(db, inc, user, data.note, request)
    return {"ok": True}


@router.get("/attachments/{attachment_id}")
def get_attachment(attachment_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    att = db.get(IncidentAttachment, attachment_id)
    if not att or not svc.can_view(user, att.incident):
        raise HTTPException(404, "Attachment not found")
    audit(db, "attachment.view", user.id, "attachment", att.id, None, request, commit=True)
    return Response(load_decrypted(att.stored_name), media_type=att.content_type,
                    headers={"Cache-Control": "private, no-store", "Content-Disposition": f'inline; filename="attachment-{att.id}"'})


@router.post("/voice/transcribe")
async def transcribe(file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rate_limiter.hit(f"transcribe:{user.id}", 20)
    data, ctype, kind = await read_validated(file)
    if kind != "audio":
        raise HTTPException(422, "Upload an audio recording.")
    try:
        text, provider = transcribe_audio(data, ctype, file.filename or "audio.webm")
    except TranscriptionUnavailable as exc:
        raise HTTPException(503, f"{exc} Use your browser's speech recognition or type the report instead.")
    except Exception as exc:
        raise HTTPException(502, f"Transcription failed ({type(exc).__name__}). Please type the report instead.")
    return {"text": text, "provider": provider}


# ------------------------------ SOS responses, cancel, live location
class SosRespondIn(BaseModel):
    response: str = Field(pattern="^(on_my_way|cannot_help|acknowledged)$")
    note: str | None = Field(default=None, max_length=500)


def _sos_log_dict(db, inc) -> dict:
    from ..services import sos
    log = sos.alert_log(db, inc)
    return {"stage": inc.sos_stage, "next_check_at": inc.sos_next_check_at.isoformat() if inc.sos_next_check_at else None,
            "dispatches": [{"to": d.recipient.full_name if d.recipient else None, "role": d.recipient_role, "channel": d.channel,
                            "stage": d.stage, "distance_km": d.distance_km, "status": d.status, "detail": d.detail,
                            "at": d.sent_at.isoformat()} for d in log["dispatches"]],
            "responses": [{"by": r.user.full_name, "response": r.response, "note": r.note, "at": r.created_at.isoformat()}
                          for r in log["responses"]]}


@router.post("/incidents/{incident_id}/sos/respond")
def sos_respond(incident_id: int, data: SosRespondIn, request: Request, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    from ..models import Incident
    from ..services import sos
    inc = db.get(Incident, incident_id)
    if not inc:
        raise HTTPException(404, "Incident not found")
    sos.respond(db, inc, user, data.response, data.note, request)
    return _sos_log_dict(db, inc)


class SosCancelIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)


@router.post("/incidents/{incident_id}/sos/cancel")
def sos_cancel(incident_id: int, data: SosCancelIn, request: Request, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    from ..services import sos
    inc = svc.get_incident_for(db, user, incident_id)
    return svc.incident_dict(sos.cancel(db, inc, user, data.note, request), detail=True)


@router.get("/incidents/{incident_id}/sos/log")
def sos_log(incident_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    inc = svc.get_incident_for(db, user, incident_id)
    return _sos_log_dict(db, inc)


class LocationIn(BaseModel):
    latitude: float
    longitude: float
    accuracy: float | None = None
    speed: float | None = None


@router.post("/location", status_code=204)
def location_ping(data: LocationIn, db: Session = Depends(get_db), user: User = Depends(require_roles("driver"))):
    from ..services import sos
    rate_limiter.hit(f"loc:{user.id}", 12)
    sos.record_location(db, user, data.latitude, data.longitude, data.accuracy, data.speed)
    return Response(status_code=204)
