"""Approved procedures: the only source the driver assistant answers procedural questions from.

Retrieval is a small keyword ranker: only the 2–3 best-matching procedures are sent to the model, so prompts stay
tiny (cheap, and far below Haiku 5.5's 100k-token price step). If the model fails, the driver is shown the
plain approved text of the best match instead.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ApprovedProcedure

STOP = set("a an the and or but if of to in on at by for with is are was were be been it this that there their they i me my "
           "we our you your do does did can could should would what when where who how why which have has had am not no "
           "so as from into about any some just get got please tell".split())

PILOT_NOTE = "PILOT SAMPLE — replace with your operator's approved wording before go-live."

DEFAULT_PROCEDURES = [
    ("passenger_medical", "Passenger taken ill or injured", "all",
     "ill unwell sick collapsed collapse faint fainted unconscious breathing seizure fit chest pain medical injured injury bleeding first aid ambulance",
     "1. Stop safely and secure the vehicle.\n2. If the passenger is unconscious, not breathing normally, has chest pain, a seizure or heavy bleeding, call 999 immediately and ask for an ambulance.\n"
     "3. Press SOS (or report Passenger safety) so control can support you and manage the service.\n4. Give first aid only if you are trained and it is safe.\n"
     "5. Do not move the passenger unless they are in immediate danger.\n6. Stay with them until help arrives and follow control's instructions."),
    ("fire_smoke", "Fire or smoke on the vehicle", "all",
     "fire smoke flames burning smell burning engine bay evacuate evacuation extinguisher",
     "1. Stop as soon as it is safe, away from buildings and fuel stations where possible.\n2. Switch off the engine/power as trained.\n"
     "3. Evacuate passengers away from the vehicle and traffic.\n4. Call 999 (fire service).\n5. Press SOS to alert control.\n"
     "6. Use an extinguisher only if trained and the fire is small. Never re-enter the vehicle."),
    ("collision", "Collision involving your vehicle", "all",
     "collision crash hit accident struck pedestrian cyclist car damage",
     "1. Stop, secure the vehicle and switch on hazard lights.\n2. Check for injuries; call 999 if anyone is hurt or the road is blocked.\n"
     "3. Press SOS or report the collision so control is informed.\n4. Do not admit liability. Exchange details as your operator requires.\n"
     "5. Take photos only when safe. Do not continue in service until control authorises it."),
    ("aggression", "Aggressive or violent passengers", "all",
     "aggressive aggression violent violence fight threatening abusive shouting drunk assault weapon knife attack antisocial",
     "1. Do not put yourself at risk. Stay calm and avoid confrontation.\n2. Keep the cab/assault screen secure where fitted.\n"
     "3. If anyone is in danger or a weapon is seen, call 999 and press SOS.\n4. Use CCTV-friendly positioning; note descriptions.\n"
     "5. Report the incident in the app so control can arrange police/BTP support."),
    ("suspicious_item", "Suspicious or unattended item", "all",
     "suspicious unattended bag package rucksack item abandoned left behind bomb hot protocol",
     "1. Do not touch, move or open the item.\n2. Apply the HOT protocol: is it Hidden, Obviously suspicious, or not Typical for the location?\n"
     "3. If it is HOT, move people away and do not use radios or phones within 15 metres.\n4. Report to control immediately (SOS if it is HOT).\n"
     "5. If it is not HOT, treat it as lost property under operator procedure."),
    ("bus_breakdown", "Bus breakdown or engine problem", "bus",
     "breakdown broken down engine stopped wont start overheating warning light mechanical fault coolant",
     "1. Stop in the safest place available, switch on hazard lights and apply the parking brake.\n2. Report a Vehicle fault in the app.\n"
     "3. Keep passengers on board unless it is unsafe; if they must leave, guide them to a safe place away from traffic.\n"
     "4. Do not attempt repairs. Wait for maintenance/recovery and control's instructions on passengers."),
    ("brake_defect", "Suspected brake defect", "bus",
     "brake brakes spongy soft pulling brake warning braking",
     "1. Reduce speed and stop as soon as it is safe.\n2. Do not continue in service with a suspected brake defect.\n"
     "3. Report a Vehicle fault (Brake problem) and wait for maintenance.\n4. Control will arrange a replacement vehicle for passengers."),
    ("train_door_fault", "Train door fault", "train",
     "door doors not closing wont close interlock door fault obstructed door",
     "1. Do not attempt to isolate or override door safety systems unless authorised under your Rule Book and operator procedures.\n"
     "2. Check for obstruction and make the platform/train interface safe.\n3. Contact the signaller and report the fault in the app.\n"
     "4. Follow fleet fault procedures and instructions from control."),
    ("track_obstruction", "Obstruction on the line", "train",
     "obstruction track line railway tree trespasser person animal debris landslip fallen",
     "1. Stop the train if you can do so safely.\n2. Make an emergency call to the signaller via GSM-R immediately.\n"
     "3. Protect the line as required by the Rule Book.\n4. Press SOS in the app so control is aware.\n"
     "5. Do not pass the obstruction until the signaller authorises movement."),
    ("signal_issue", "Signal or signalling irregularity", "train",
     "signal signals spad passed at danger aspect irregularity signalling",
     "1. Stop the train if required and contact the signaller immediately.\n2. Report exactly what you observed.\n"
     "3. Do not move until authorised by the signaller.\n4. Record the observation in the app (Signal or signalling observation)."),
    ("adverse_weather", "Heavy rain, flooding or strong wind", "all",
     "weather rain flooding flood standing water wind gusts storm visibility fog",
     "1. Follow your operator's adverse-weather procedure and any speed restrictions.\n2. Do not drive through flood water of unknown depth.\n"
     "3. Report hazards (flooding, fallen trees, debris) in the app so others are warned.\n4. Check the Weather page for forecast warnings on your route."),
    ("snow_ice", "Snow and ice", "all",
     "snow ice icy frost slippery cold freezing gritting",
     "1. Allow longer stopping distances and follow operator winter procedures.\n2. Warn passengers about slippery steps and platforms.\n"
     "3. Report untreated roads, frozen points or dangerous surfaces in the app."),
    ("fitness_to_drive", "Feeling unwell, tired or unfit to drive", "all",
     "tired fatigue fatigued sleepy unwell stressed stress unfit shaken trauma upset wellbeing",
     "1. If you feel unfit to drive, stop safely and tell control or your supervisor straight away — you will not be expected to continue.\n"
     "2. Do not drive while fatigued or unwell.\n3. After a traumatic incident, ask about trauma support and the employee assistance programme."),
    ("accessibility", "Accessibility assistance and ramps", "all",
     "wheelchair ramp accessibility accessible mobility pushchair guide dog assistance",
     "1. Offer assistance politely and deploy the ramp as trained.\n2. If the ramp or lift fails, report an Accessibility problem in the app.\n"
     "3. Control will arrange alternative transport if the passenger cannot travel."),
    ("overcrowding", "Overcrowding", "all",
     "overcrowding overcrowded crowded full standing crush capacity",
     "1. Do not exceed the vehicle's licensed capacity.\n2. Ask passengers to move down and wait for the next service if full.\n"
     "3. Report severe overcrowding to control so extra capacity can be arranged."),
]


def _terms(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9']+", text.lower()):
        if w in STOP or len(w) < 3:
            continue
        for suf in ("ing", "ed", "es", "s"):
            if w.endswith(suf) and len(w) - len(suf) >= 3:
                w = w[: -len(suf)]
                break
        out.append(w)
    return out


def seed_defaults(db: Session) -> int:
    n = 0
    for code, title, tt, kw, body in DEFAULT_PROCEDURES:
        if not db.scalar(select(ApprovedProcedure).where(ApprovedProcedure.code == code)):
            db.add(ApprovedProcedure(code=code, title=title, transport_type=tt, keywords=kw, body=body,
                                     version="pilot-1", approved_by=PILOT_NOTE))
            n += 1
    db.commit()
    return n


def search(db: Session, query: str, transport_type: str | None = None, k: int = 3, min_score: float = 2.0) -> list[tuple[ApprovedProcedure, float]]:
    q = set(_terms(query))
    if not q:
        return []
    stmt = select(ApprovedProcedure).where(ApprovedProcedure.is_active.is_(True))
    if transport_type:
        stmt = stmt.where(ApprovedProcedure.transport_type.in_(("all", transport_type)))
    scored = []
    for p in db.scalars(stmt):
        title, kw, body = set(_terms(p.title)), set(_terms(p.keywords)), set(_terms(p.body))
        score = 3 * len(q & title) + 2 * len(q & kw) + 0.5 * len(q & body)
        if score >= min_score:
            scored.append((p, score))
    scored.sort(key=lambda x: -x[1])
    return scored[:k]


def as_prompt(procs: list[ApprovedProcedure]) -> str:
    if not procs:
        return "(no approved procedure matched this question)"
    return "\n\n".join(f"[{p.title}] (procedure id {p.id}, version {p.version})\n{p.body}" for p in procs)
