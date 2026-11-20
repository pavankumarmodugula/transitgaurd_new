"""AI incident analysis.

Pipeline:
  1. Rule-based analysis always runs (fast, offline, deterministic).
  2. If an LLM provider (Gemini or OpenAI) is configured, it is asked to classify,
     extract and summarise. Its output is validated against the known category list.
  3. A life-safety *floor* from the rules is applied: AI may raise severity but can
     never lower it below what the safety keywords demand.
  4. Recommendations come ONLY from the operator-approved escalation matrix below,
     never from free-form model text. AI does not make safety-critical decisions.
  5. If the provider fails, we fall back to the rules result and record the error.
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field

from ..catalog import CATEGORY_RULES, DEFAULT_CATEGORIES, SAFETY_FLOOR_RULES
from ..config import get_settings
from ..models import SEVERITIES, SEVERITY_RANK

log = logging.getLogger("transitguard.ai")
settings = get_settings()

CATEGORY_INFO = {c[0]: {"name": c[1], "group": c[2], "transport_type": c[3], "default_severity": c[4], "team": c[5]} for c in DEFAULT_CATEGORIES}

AI_DISCLAIMER = ("AI-generated assessment — not verified. A control-room operator reviews every report and may change the "
                 "category or severity. Approved operator procedures and emergency services always take priority.")

FORBIDDEN_OUTPUT = re.compile(
    r"(continue (driving|service|operating|in service|your journey|the journey)|safe to (continue|proceed|drive|move)|"
    r"you (may|can) (proceed|continue|move)|authori[sz]ed? to (proceed|continue|move)|bypass|disable (the )?(safety|alarm|interlock)|"
    r"override (the )?(safety|interlock|door)|ignore (the )?(signal|speed|rule|restriction)|isolate (the )?(dsd|tpws|aws|interlock|brake))",
    re.I,
)

NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                "a": 1, "an": 1, "several": 3, "many": 5}


@dataclass
class Analysis:
    category_code: str
    category_name: str
    severity: str
    confidence: float
    summary: str
    extracted: dict = field(default_factory=dict)
    recommendations: list[str] = field(default_factory=list)
    team: str = "Operations"
    provider: str = "rules"
    model: str | None = None
    ai_severity: str | None = None
    safety_floor: str | None = None
    safety_floor_applied: bool = False
    error: str | None = None
    disclaimer: str = AI_DISCLAIMER

    def to_dict(self) -> dict:
        return asdict(self)


def max_severity(*sevs: str | None) -> str:
    vals = [s for s in sevs if s in SEVERITY_RANK]
    return max(vals, key=lambda s: SEVERITY_RANK[s]) if vals else "low"


# ---------------------------------------------------------------- rules
def _search(patterns: list[str], text: str) -> list[str]:
    hits = []
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            hits.append(m.group(0))
    return hits


def safety_floor(text: str) -> tuple[str | None, list[str]]:
    for sev, patterns in SAFETY_FLOOR_RULES:
        hits = _search(patterns, text)
        if hits:
            return sev, hits
    return None, []


def rule_category(text: str, transport_type: str) -> tuple[str, list[str]]:
    for code, transport, patterns in CATEGORY_RULES:
        if transport and transport != transport_type:
            continue
        hits = _search(patterns, text)
        if hits:
            return code, hits
    return "operational_other", []


def extract_details(text: str, transport_type: str) -> dict:
    out: dict = {}
    m = re.search(r"\b(bus|coach|train|unit|vehicle|service)\s*(?:no\.?|number|#)?\s*([A-Z]?\d[\w-]{0,8})\b", text, re.I)
    if m:
        out["vehicle_mentioned"] = f"{m.group(1).lower()} {m.group(2)}"
    m = re.search(r"\broute\s*(?:no\.?|number)?\s*([A-Z]?\d[\w-]{0,6})\b", text, re.I)
    if m:
        out["route_mentioned"] = m.group(1)
    m = None
    for preps in ("near|outside|opposite|approaching|between|just after|just before", "at|on|by"):
        m = re.search(rf"\b({preps})\s+((?:the\s+)?[A-Za-z0-9'&\- ]{{3,60}}?)(?=[.,;!?]|$|\s+and\s|\s+which\s|\s+with\s)", text, re.I)
        if m:
            break
    if m:
        loc = m.group(2).strip()
        if loc.lower() not in ("the", "the road", "board", "the bus", "the train", "fire", "me"):
            out["location_mentioned"] = f"{m.group(1).lower()} {loc}"
    m = re.search(r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|a|an|several|many)\s+(passengers?|people|persons?|casualt\w+|children|child|man|woman|person)\b", text, re.I)
    if m:
        n = m.group(1).lower()
        out["people_involved"] = int(n) if n.isdigit() else NUMBER_WORDS.get(n, 1)
    hazards = sorted({h.lower() for h in re.findall(r"\b(smoke|fire|flames|blood|bleeding|knife|weapon|ice|flood\w*|fog|tree|debris|fuel leak|oil|glass|wires?)\b", text, re.I)})
    if hazards:
        out["hazards"] = hazards
    if re.search(r"\b(injur\w*|hurt|bleeding|collapsed|unconscious)\b", text, re.I):
        out["injuries_reported"] = True
    out["transport_type"] = transport_type
    return out


def _rules_summary(code: str, text: str, extracted: dict, transport_type: str) -> str:
    name = CATEGORY_INFO.get(code, {}).get("name", "Incident")
    parts = [f"{name} reported by {transport_type} driver"]
    if extracted.get("vehicle_mentioned"):
        parts.append(f"on {extracted['vehicle_mentioned']}")
    if extracted.get("location_mentioned"):
        parts.append(extracted["location_mentioned"])
    s = " ".join(parts) + "."
    if extracted.get("injuries_reported"):
        s += " Possible injuries reported."
    if extracted.get("hazards"):
        s += " Hazards mentioned: " + ", ".join(extracted["hazards"]) + "."
    clean = " ".join(text.split())
    s += f' Driver said: "{clean[:180]}{"…" if len(clean) > 180 else ""}"'
    return s


# ---------------------------------------------------------------- approved escalation matrix
def approved_recommendations(code: str, severity: str, transport_type: str) -> list[str]:
    info = CATEGORY_INFO.get(code, {"group": "operational", "team": "Operations", "name": "Incident"})
    group = info["group"]
    recs: list[str] = []
    if severity == "critical":
        recs.append("If anyone's life is at risk, call 999 now. This app does not contact emergency services for you.")
        if transport_type == "train":
            recs.append("Make an emergency call to the signaller via GSM-R / cab radio as required by the Rule Book.")
        recs.append("Follow your operator's approved emergency procedure for this situation.")
    if group == "vehicle_fault":
        recs.append("Do not attempt repairs or bypass any safety system. Wait for maintenance or control instructions.")
        recs.append("Do not continue in service unless control explicitly authorises it under approved procedures.")
    elif group == "infrastructure":
        recs.append("Do not pass the hazard. Report it to the signaller and await authorised instructions.")
    elif group == "passenger_safety":
        if code == "suspicious_item":
            recs.append("Do not touch or move the item. Apply the HOT protocol and follow operator security procedure.")
        elif code in ("violence_security", "aggressive_behaviour"):
            recs.append("Do not put yourself at risk. Keep the cab secure where procedures allow and call 999 if anyone is in danger.")
        elif code in ("medical_emergency", "passenger_accident"):
            recs.append("Give first aid only if trained and safe to do so. Call 999 for a medical emergency.")
        else:
            recs.append("Follow the operator's passenger-safety procedure and keep control informed.")
    elif group == "weather":
        recs.append("Follow your operator's adverse-weather procedure and any speed restrictions in force.")
    elif group == "route":
        recs.append("Stop safely and await a control-approved diversion. Do not improvise a route through closures.")
    recs.append(f"Control room notified — suggested team: {info['team']}.")
    return recs


# ---------------------------------------------------------------- LLM
from .llm import LLMError, active_provider, complete, parse_json  # noqa: E402


def _prompt(text: str, transport_type: str) -> str:
    cats = [f"{code}: {i['name']} ({i['transport_type']})" for code, i in CATEGORY_INFO.items()
            if i["transport_type"] in ("all", transport_type)]
    return (
        f"A {transport_type} driver submitted the report below. Classify it.\n\n"
        "Allowed category codes:\n" + "\n".join(cats) + "\n\n"
        "Severity definitions: critical = immediate danger to life or serious safety risk; high = major operational "
        "or safety disruption; medium = vehicle, infrastructure or passenger issue requiring attention; low = general "
        "operational issue or observation.\n\n"
        "Return ONLY a JSON object: {\"category_code\": str, \"severity\": \"low|medium|high|critical\", \"confidence\": 0-1, "
        "\"summary\": str (max 2 sentences, factual, for a controller), \"extracted\": {\"vehicle_mentioned\": str|null, "
        "\"location_mentioned\": str|null, \"people_involved\": int|null, \"injuries_reported\": bool, \"hazards\": [str]}}\n\n"
        f"Driver report: \"\"\"{text}\"\"\""
    )


CLASSIFY_SYSTEM = ("You are an incident triage assistant for a UK public-transport control room. You classify reports only. "
                   "You must NOT give operational instructions or decide whether a vehicle may continue; humans decide that. "
                   "Reply with JSON only.")


def _llm_json(text: str, transport_type: str, images, user_id=None) -> tuple[dict, str, str]:
    res = complete(CLASSIFY_SYSTEM, [{"role": "user", "content": _prompt(text, transport_type)}], purpose="classify",
                   user_id=user_id, images=images, max_tokens=400, json_mode=True)
    return parse_json(res.text), res.provider, res.model


# ---------------------------------------------------------------- public API
def analyze_report(text: str, transport_type: str, images: list[tuple[bytes, str]] | None = None,
                   driver_category: str | None = None, allowed_codes: set[str] | None = None,
                   use_llm: bool = True, user_id: int | None = None) -> Analysis:
    """use_llm=False forces the rule-based path (used for SOS: nothing in the SOS path waits on a model)."""
    images = images or []
    text = (text or "").strip() or "(no text — image report)"
    allowed = allowed_codes or set(CATEGORY_INFO)

    rule_code, _hits = rule_category(text, transport_type)
    floor, floor_hits = safety_floor(text)
    extracted = extract_details(text, transport_type)
    rule_sev = max_severity(CATEGORY_INFO.get(rule_code, {}).get("default_severity", "low"), floor)

    a = Analysis(category_code=rule_code, category_name=CATEGORY_INFO.get(rule_code, {}).get("name", rule_code),
                 severity=rule_sev, confidence=0.6 if _hits else 0.3,
                 summary=_rules_summary(rule_code, text, extracted, transport_type), extracted=extracted,
                 ai_severity=rule_sev, safety_floor=floor)

    provider = active_provider() if use_llm else "rules"
    if provider != "rules":
        try:
            raw, used_provider, used_model = _llm_json(text, transport_type, images, user_id)
            code = raw.get("category_code")
            sev = raw.get("severity")
            if code not in allowed or sev not in SEVERITIES:
                raise ValueError(f"invalid model output: {code!r}/{sev!r}")
            summary = str(raw.get("summary") or "").strip()[:600]
            if not summary or FORBIDDEN_OUTPUT.search(summary):
                summary = _rules_summary(code, text, extracted, transport_type)
            model_ex = raw.get("extracted") or {}
            merged = {**extracted, **{k: v for k, v in model_ex.items() if v not in (None, "", [])}}
            a.category_code, a.ai_severity, a.summary, a.extracted = code, sev, summary, merged
            a.category_name = CATEGORY_INFO.get(code, {}).get("name", code)
            a.confidence = float(raw.get("confidence") or 0.7)
            a.provider = used_provider
            a.model = used_model
        except Exception as exc:  # network, quota, malformed output → fall back
            log.warning("AI provider %s failed, using rules: %s", provider, exc)
            a.error = f"{provider} unavailable ({type(exc).__name__}); rule-based fallback used"

    if driver_category and driver_category in allowed:
        a.extracted["driver_selected_category"] = driver_category
        a.category_code = driver_category
        a.category_name = CATEGORY_INFO.get(driver_category, {}).get("name", driver_category)

    cat_default = CATEGORY_INFO.get(a.category_code, {}).get("default_severity", "low")
    final = max_severity(a.ai_severity, floor, cat_default)
    a.safety_floor_applied = bool(floor) and SEVERITY_RANK[final] > SEVERITY_RANK.get(a.ai_severity or "low", 0) and final == floor
    a.severity = final
    if floor_hits:
        a.extracted["safety_keywords"] = floor_hits[:5]
    a.team = CATEGORY_INFO.get(a.category_code, {}).get("team", "Operations")
    a.recommendations = approved_recommendations(a.category_code, a.severity, transport_type)
    return a


class TranscriptionUnavailable(Exception):
    pass


def transcribe_audio(data: bytes, mime: str, filename: str = "audio.webm") -> tuple[str, str]:
    """Server-side speech-to-text. Returns (text, provider)."""
    from .llm import transcribe
    try:
        return transcribe(data, mime, filename)
    except LLMError as exc:
        raise TranscriptionUnavailable(str(exc))


def explain_weather(warning_type: str, severity: str, details: str, transport_type: str | None) -> str:
    """Plain-English driver alert built from approved templates (deterministic and safe)."""
    who = {"bus": "your route", "train": "your line of route"}.get(transport_type or "", "routes in this area")
    base = {
        "heavy_rain": f"Heavy rainfall is forecast along {who}. Reduced visibility and slippery surfaces may affect your journey.",
        "flooding": f"Rainfall totals forecast along {who} could lead to surface water or flooding, including at low points, underpasses and cuttings.",
        "strong_wind": f"Strong wind gusts are forecast along {who}. Watch for fallen trees, debris and exposed sections.",
        "snow_ice": f"Snow or ice is forecast along {who}. Road and rail surfaces, points and platforms may be slippery.",
        "fog": f"Fog and reduced visibility are forecast along {who}.",
        "extreme_heat": f"Very high temperatures are forecast along {who}. Heat can affect vehicles, rails and passengers.",
        "extreme_cold": f"Very low temperatures are forecast along {who}. Expect frost and ice risks.",
    }.get(warning_type, f"Adverse weather is forecast along {who}.")
    tail = " Follow your operator's approved safety procedures and any speed restrictions in force, and report any hazards you see."
    if transport_type == "train" and warning_type in ("heavy_rain", "flooding", "strong_wind", "extreme_heat", "snow_ice"):
        tail = " Infrastructure disruption is possible. Follow Rule Book and operator adverse-weather instructions and report hazards to the signaller."
    return f"{base} ({details}).{tail} This is a FORECAST, not a verified incident."
