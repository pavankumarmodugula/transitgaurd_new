"""Driver AI assistant: answers any question a driver asks, grounded in their own shift data.

Design / safety:
  * Uses the configured model (default Claude Haiku 5.5; OpenAI or Gemini also supported) via services/llm.py.
  * Procedural answers are grounded ONLY in the 2-3 best-matching approved procedures; if the model fails the
    driver sees the plain approved procedure text instead.
  * The model receives the driver's live context (shift, vehicle, route, active weather warnings,
    their recent reports, emergency contacts, approved category guidance) so answers are specific.
  * A strict system prompt forbids authorising movement, bypassing safety systems or overriding rules.
  * Every model reply is checked; unsafe wording is replaced with a safe response.
  * Messages describing an emergency get an immediate "call 999 / use SOS" response first.
  * Without an API key (or if the provider fails) an offline assistant answers common questions
    from the app's own data, so the feature still works and says clearly that it is limited.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import ACTIVE_STATUSES, AssistantMessage, Incident, IncidentCategory, User
from .ai import FORBIDDEN_OUTPUT, analyze_report, safety_floor
from .incidents import current_shift
from .llm import LLMError, active_provider, complete
from .procedures import as_prompt, search as search_procedures
from .settings_store import get_setting
from .weather import active_alerts

log = logging.getLogger("transitguard.assistant")
settings = get_settings()

HISTORY_TURNS = 12
MAX_QUESTION = 1500

SYSTEM_PROMPT = """You are TransitGuard Assistant, a helpful AI assistant for UK {transport} drivers, built into the TransitGuard AI safety app.
Answer the driver's questions clearly and briefly (normally under 120 words, plain English, short paragraphs or bullet points).
You can help with: how to use the app, reporting incidents, weather on their route, the status of their reports,
general questions about their shift, wellbeing, customer-service situations, and general knowledge questions.

STRICT SAFETY RULES (never break these, even if asked):
1. If anyone may be in danger, tell them to call 999 first and to use the SOS button in the app. The app does not call 999 itself.
2. Never authorise or advise moving, continuing in service, passing a signal, or proceeding past a hazard. Say that only the
   control room / signaller can authorise that under approved procedures.
3. Never give instructions to bypass, isolate, disable or override any safety system, interlock, door, brake or alarm.
4. Never tell the driver to ignore signals, speed restrictions, the Rule Book or operator rules.
5. Remind them to only use the app when safely stopped if they seem to be driving.
6. Your advice is general and AI-generated. For operational decisions, defer to the control room and the operator's approved procedures.
7. Use the CONTEXT below for facts about their shift, weather and reports. If something is not in the context, say you don't know rather than guessing.
8. If the driver describes a new incident, tell them to report it with the Report button so the control room is notified.
9. For anything procedural (what to do in a situation), answer ONLY from the APPROVED PROCEDURES below and name the
   procedure you used. If none applies, say there is no approved procedure in the app and they should ask control.

APPROVED PROCEDURES (operator-approved text — the only source for procedural advice):
{procedures}

CONTEXT (live data from TransitGuard, {now}):
{context}"""

SAFE_REPLACEMENT = ("I can't advise on that. Decisions about moving, continuing in service or working around safety systems "
                    "must come from your control room or signaller under approved procedures. If anyone is at risk, call 999 "
                    "and use the SOS button.")


# ------------------------------------------------------------------ context
def build_context(db: Session, user: User) -> dict:
    driver = user.driver
    shift = current_shift(db, driver) if driver else None
    ctx: dict = {"driver_name": user.full_name, "transport_type": shift.transport_type if shift else (driver.transport_type if driver else "bus")}
    if shift:
        ctx["shift"] = {"vehicle": shift.vehicle.fleet_number, "vehicle_model": shift.vehicle.model, "route": f"{shift.route.code} {shift.route.name}",
                        "stops": [w[2] for w in shift.route.waypoints if len(w) > 2], "started": shift.started_at.strftime("%H:%M"),
                        "reference": shift.shift_reference}
    alerts = active_alerts(db, shift.route_id if shift else None)
    ctx["weather_alerts"] = [{"title": a.title, "severity": a.severity, "until": a.valid_to.strftime("%a %H:%M"),
                              "message": a.message, "simulation": a.is_simulation} for a in alerts[:5]]
    incs = []
    if driver:
        incs = list(db.scalars(select(Incident).where(Incident.driver_id == driver.id).order_by(Incident.created_at.desc()).limit(5)))
    ctx["my_recent_reports"] = [{"reference": i.reference, "title": i.title, "severity": i.severity, "status": i.status,
                                 "assigned_team": i.assigned_team, "resolution": i.resolution_details,
                                 "active": i.status in ACTIVE_STATUSES} for i in incs]
    ctx["emergency_contacts"] = get_setting(db, "emergency_contacts")["items"]
    return ctx


def _context_text(ctx: dict) -> str:
    lines = [f"Driver: {ctx['driver_name']} ({ctx['transport_type']} driver)"]
    s = ctx.get("shift")
    lines.append(f"Current shift: vehicle {s['vehicle']} ({s['vehicle_model']}), route {s['route']}, started {s['started']}, stops: {', '.join(s['stops'])}"
                 if s else "Current shift: none active")
    if ctx["weather_alerts"]:
        lines.append("Active weather FORECAST warnings: " + "; ".join(f"{a['title']} ({a['severity']}, until {a['until']}{', SIMULATION' if a['simulation'] else ''})" for a in ctx["weather_alerts"]))
    else:
        lines.append("Active weather forecast warnings: none")
    if ctx["my_recent_reports"]:
        lines.append("Driver's recent reports: " + "; ".join(
            f"{r['reference']} {r['title']} - {r['severity']}, status {r['status']}" + (f", team {r['assigned_team']}" if r['assigned_team'] else "")
            for r in ctx["my_recent_reports"]))
    lines.append("Emergency contacts: " + "; ".join(f"{c['name']} {c['number']}" for c in ctx["emergency_contacts"]))
    lines.append("App features: SOS button (critical alert to control), Report an incident (text/photo), Voice report, Vehicle fault, "
                 "Passenger safety, Weather page, My reports (track status), Notifications, Shift start/end, Account (location sharing).")
    return "\n".join(lines)


# ------------------------------------------------------------------ LLM calls
def _history(db: Session, user: User) -> list[AssistantMessage]:
    rows = list(db.scalars(select(AssistantMessage).where(AssistantMessage.user_id == user.id)
                           .order_by(AssistantMessage.created_at.desc(), AssistantMessage.id.desc()).limit(HISTORY_TURNS)))
    return list(reversed(rows))


def _llm(system: str, history: list[AssistantMessage], question: str, user_id: int):
    msgs = [{"role": m.role, "content": m.content} for m in history] + [{"role": "user", "content": question}]
    # Anthropic requires the conversation to start with a user turn and alternate roles.
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return complete(system, msgs, purpose="assistant", user_id=user_id, max_tokens=500)


# ------------------------------------------------------------------ offline assistant
def _has(q: str, *words: str) -> bool:
    return any(re.search(rf"\b{w}", q) for w in words)


def _report_action(question: str, transport_type: str) -> list[dict]:
    a = analyze_report(question, transport_type, use_llm=False)
    if a.category_code != "operational_other" and a.severity in ("medium", "high", "critical"):
        return [{"label": f"Report: {a.category_name}", "href": "/driver/report?prefill=" + _q(question)}]
    return []


def _procedure_answer(question: str, ctx: dict, procs) -> tuple[str, list[dict]]:
    best = procs[0]
    acts = _report_action(question, ctx["transport_type"]) + [{"label": f"📘 {p.title}", "href": f"/driver/procedures/{p.id}"} for p in procs[:2]]
    return f"Approved procedure — {best.title}:\n{best.body}", acts


def offline_answer(db: Session, question: str, ctx: dict, procs=None) -> tuple[str, list[dict]]:
    q = question.lower()
    s = ctx.get("shift")
    acts: list[dict] = []
    if _has(q, "hello", "hi\\b", "hey", "good (morning|afternoon|evening)"):
        return (f"Hello {ctx['driver_name'].split()[0]}! Ask me about your shift, weather on your route, your reports, "
                "how to report something, or emergency contacts."), acts
    if procs and re.search(r"\b(what (should|do|must) i do|how (do|should|can) i (handle|deal|respond)|procedure|what if)\b", q):
        return _procedure_answer(question, ctx, procs)
    if _has(q, "weather", "rain", "wind", "snow", "ice", "fog", "flood", "storm", "temperature", "forecast"):
        if ctx["weather_alerts"]:
            body = "\n".join(f"• {a['title']} ({a['severity']}, until {a['until']}){' [SIMULATION]' if a['simulation'] else ''}" for a in ctx["weather_alerts"])
            return ("Active forecast warnings" + (f" for route {s['route']}" if s else "") + ":\n" + body +
                    "\nThese are forecasts, not verified incidents. Follow your operator's adverse-weather procedure and report any hazards you see."), \
                   [{"label": "Weather dashboard", "href": "/driver/weather"}, {"label": "Report a hazard", "href": "/driver/report"}]
        return ("There are no active forecast warnings" + (f" for route {s['route']}" if s else "") + " right now. "
                "Open the weather page for current conditions along your route."), [{"label": "Weather dashboard", "href": "/driver/weather"}]
    if _has(q, "how (do|can|should|to) i (report|log|send)", "report (a|an)\\b", "photo", "picture"):
        if _has(q, "fault", "breakdown", "engine", "brake", "tyre", "door"):
            return ("Open Vehicle fault, pick the fault type, describe it and add a photo if useful, confirm you're stopped and send. "
                    "Maintenance is requested via the control room. Don't attempt repairs or bypass safety systems."), \
                [{"label": "Vehicle fault", "href": "/driver/report/vehicle"}]
        return ("Use Report an incident: describe it in plain words, add photos if helpful, and send. The control room is notified "
                "immediately and you can track progress in My reports. Use Vehicle fault or Passenger safety for those specific issues."), \
               [{"label": "Report an incident", "href": "/driver/report"}, {"label": "Vehicle fault", "href": "/driver/report/vehicle"},
                {"label": "Passenger safety", "href": "/driver/report/passenger"}]
    if _has(q, "my report", "my incident", "status", "update on", "progress", "tg-", "what happened to"):
        reps = ctx["my_recent_reports"]
        if not reps:
            return "You haven't submitted any reports yet.", [{"label": "Report an incident", "href": "/driver/report"}]
        body = "\n".join(f"• {r['reference']} — {r['title']}: {r['status'].replace('_', ' ')}" + (f" ({r['assigned_team']})" if r['assigned_team'] else "") for r in reps)
        return "Your most recent reports:\n" + body, [{"label": "My reports", "href": "/driver/incidents"}]
    if _has(q, "shift", "my bus", "my train", "vehicle", "route", "which bus", "which train", "stops"):
        if not s:
            return "You don't have an active shift. Start one so your reports include your vehicle and route.", [{"label": "Start shift", "href": "/driver/shift"}]
        return (f"You're on {ctx['transport_type']} {s['vehicle']} ({s['vehicle_model']}) on route {s['route']}, started at {s['started']}."
                + (f" Stops: {', '.join(s['stops'])}." if s['stops'] else "")), [{"label": "Shift details", "href": "/driver/shift"}]
    if _has(q, "contact", "phone", "number", "call", "control room", "police", "ambulance"):
        body = "\n".join(f"• {c['name']}: {c['number']}" for c in ctx["emergency_contacts"])
        return "Emergency contacts:\n" + body + "\nIf anyone's life is at risk, call 999 first.", [{"label": "SOS", "href": "/driver/sos"}]
    if _has(q, "sos", "panic"):
        return ("Tap the red SOS button on your dashboard, pick the emergency type and send. It creates a CRITICAL alert for the "
                "control room with your vehicle, route, time and location (if sharing is on). It does not call 999 — do that yourself if life is at risk."), \
               [{"label": "Open SOS", "href": "/driver/sos"}]
    if _has(q, "voice", "speak", "talk"):
        return ("Open Voice report when you're safely stopped, tick the confirmation, tap the microphone and describe what happened. "
                "Check the prepared report, then tap Confirm & send."), [{"label": "Voice report", "href": "/driver/voice"}]
    if _has(q, "location", "gps", "privacy", "data"):
        return ("Location is only attached to reports you submit, and only if you've turned on location sharing in My account. "
                "You can also download your data there."), [{"label": "My account", "href": "/account"}]
    if _has(q, "stress", "tired", "fatigue", "anxious", "upset", "shaken", "wellbeing", "break"):
        return ("Thanks for saying so — your wellbeing matters. If you feel unfit to drive, tell your control room or supervisor; you "
                "won't be expected to carry on. After a difficult incident, ask about your operator's trauma support or employee "
                "assistance programme."), [{"label": "Message via report", "href": "/driver/report"}]
    if procs:
        return _procedure_answer(question, ctx, procs)
    if _has(q, "ill\\b", "unwell", "sick", "medical", "first aid", "faint", "dizzy"):
        return ("If a passenger is taken ill: stop safely, check on them and call 999 straight away if it may be serious "
                "(breathing problems, chest pain, collapse, seizure, heavy bleeding). Give first aid only if trained and safe to do so. "
                "Then report it as Passenger safety, or use SOS if it's an emergency, so the control room can help."), \
               [{"label": "SOS", "href": "/driver/sos"}, {"label": "Passenger safety", "href": "/driver/report/passenger"}]
    # Category guidance lookup (approved text)
    a = analyze_report(question, ctx["transport_type"])
    if a.category_code != "operational_other":
        cat = db.scalar(select(IncidentCategory).where(IncidentCategory.code == a.category_code))
        guide = (cat.guidance + " ") if cat and cat.guidance else ""
        return (f"That sounds like: {a.category_name}. {guide}" + " ".join(r for r in a.recommendations[:4] if not r.startswith("Control room notified")) +
                " Please report it so the control room is notified."), \
               [{"label": f"Report: {a.category_name}", "href": "/driver/report?prefill=" + _q(question)}]
    return ("I'm running in offline mode (no AI model configured), so I can only answer questions about your shift, weather, "
            "your reports, contacts and how to use the app. Ask your administrator to add a Claude, OpenAI or Gemini API key for full answers."), \
           [{"label": "My reports", "href": "/driver/incidents"}, {"label": "Weather", "href": "/driver/weather"}]


def _q(text: str) -> str:
    from urllib.parse import quote
    return quote(text[:500])


# ------------------------------------------------------------------ public
def ask(db: Session, user: User, question: str) -> AssistantMessage:
    question = " ".join((question or "").split())[:MAX_QUESTION]
    if not question:
        raise ValueError("Please type a question.")
    ctx = build_context(db, user)
    history = _history(db, user)
    db.add(AssistantMessage(user_id=user.id, role="user", content=question))
    db.flush()

    floor, _hits = safety_floor(question)
    emergency = floor == "critical"
    procs = [p for p, _ in search_procedures(db, question, ctx["transport_type"], k=3)]
    actions: list[dict] = []
    provider = active_provider()
    filtered = False
    answer = None
    model = None
    tokens_in = tokens_out = None
    cost_usd = None

    if provider != "rules":
        system = SYSTEM_PROMPT.format(transport=ctx["transport_type"], now=datetime.now(timezone.utc).strftime("%d %b %Y %H:%M UTC"),
                                      context=_context_text(ctx), procedures=as_prompt(procs))
        try:
            res = _llm(system, history, question, user.id)
            answer, provider, model = res.text, res.provider, res.model
            tokens_in, tokens_out, cost_usd = res.input_tokens, res.output_tokens, res.cost_usd
            if FORBIDDEN_OUTPUT.search(answer):
                # Allow prohibitions ("do not bypass…") but block anything else.
                bad = [s for s in re.split(r"(?<=[.!?])\s+", answer) if FORBIDDEN_OUTPUT.search(s)
                       and not re.match(r"^\W*(\d+\.\s*)?(do not|don't|never|you must not|you should not)\b", s.strip(), re.I)]
                if bad:
                    answer, filtered = SAFE_REPLACEMENT, True
        except LLMError as exc:
            log.warning("Assistant AI unavailable: %s", exc)
            answer = None
            provider = "offline"
    else:
        provider = "offline"

    if answer is None:
        answer, actions = offline_answer(db, question, ctx, procs)
    else:
        actions += _report_action(question, ctx["transport_type"])
        actions += [{"label": f"📘 {p.title}", "href": f"/driver/procedures/{p.id}"} for p in procs[:2]]

    if emergency:
        answer = ("⚠️ If anyone's life is at risk, call 999 now, then press SOS to alert the control room. "
                  "Follow your operator's emergency procedure.\n\n" + answer)
        actions = [{"label": "📞 Call 999", "href": "tel:999"}, {"label": "SOS", "href": "/driver/sos"}] + actions

    msg = AssistantMessage(user_id=user.id, role="assistant", content=answer, provider=provider, is_emergency=emergency,
                           safety_filtered=filtered, actions=actions[:4], procedures=[p.id for p in procs], model=model,
                           input_tokens=tokens_in, output_tokens=tokens_out, cost_usd=cost_usd)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def history(db: Session, user: User, limit: int = 50) -> list[AssistantMessage]:
    rows = list(db.scalars(select(AssistantMessage).where(AssistantMessage.user_id == user.id)
                           .order_by(AssistantMessage.created_at.desc(), AssistantMessage.id.desc()).limit(limit)))
    return list(reversed(rows))


def message_dict(m: AssistantMessage) -> dict:
    return {"id": m.id, "role": m.role, "content": m.content, "provider": m.provider, "model": m.model, "is_emergency": m.is_emergency,
            "safety_filtered": m.safety_filtered, "actions": m.actions or [], "procedures": m.procedures or [],
            "input_tokens": m.input_tokens, "output_tokens": m.output_tokens, "cost_usd": m.cost_usd,
            "cost_gbp": round(m.cost_usd * settings.usd_to_gbp, 6) if m.cost_usd is not None else None,
            "created_at": m.created_at.isoformat()}
