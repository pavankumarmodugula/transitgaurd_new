"""AI classification, safety floor and approved-escalation guarantees (rule-based mode, no network)."""
import re

import pytest

from app.services.ai import FORBIDDEN_OUTPUT, analyze_report, approved_recommendations

SPEC_EXAMPLES = [
    ("There is smoke coming from the engine.", "bus", "fire_smoke", "critical"),
    ("A passenger has collapsed.", "train", "medical_emergency", "critical"),
    ("The train doors are not closing.", "train", "train_door_fault", "high"),
    ("There is an accident blocking the road.", "bus", "road_blocked", "high"),
    ("A tree has fallen across the railway.", "train", "track_obstruction", "critical"),
    ("The vehicle has developed a mechanical fault.", "bus", "vehicle_breakdown", "high"),
    ("My bus engine has stopped working.", "bus", "vehicle_breakdown", "high"),
    ("There is an unattended bag on the upper deck.", "bus", "suspicious_item", "high"),
    ("A man has a knife and is threatening passengers.", "bus", "violence_security", "critical"),
    ("The bus is overcrowded at every stop.", "bus", "overcrowding", "medium"),
]


@pytest.mark.parametrize("text,transport,category,severity", SPEC_EXAMPLES)
def test_spec_examples(text, transport, category, severity):
    a = analyze_report(text, transport)
    assert a.category_code == category
    assert a.severity == severity
    assert a.summary and a.recommendations


def test_voice_example_extraction():
    a = analyze_report("I am driving bus 42 and there is a vehicle accident blocking the road near the next junction.", "bus")
    assert a.category_code == "road_blocked"
    assert a.extracted["vehicle_mentioned"] == "bus 42"
    assert a.extracted["location_mentioned"] == "near the next junction"


def test_safety_floor_cannot_be_lowered_by_driver_category():
    # Driver picks a low-severity category, but the words describe a life-safety risk.
    a = analyze_report("Passenger collapsed and is not breathing, ramp also broken", "bus", driver_category="accessibility")
    assert a.category_code == "accessibility"
    assert a.severity == "critical"


def test_critical_recommendations_point_to_999_and_never_authorise_continuing():
    for code in ("track_obstruction", "brake_problem", "medical_emergency", "train_fault"):
        recs = approved_recommendations(code, "critical", "train")
        text = " ".join(recs)
        assert "999" in text
        # Anything that mentions continuing/bypassing must be a prohibition ("Do not ...").
        for sentence in re.split(r"(?<=\.)\s+", text):
            if FORBIDDEN_OUTPUT.search(sentence):
                assert sentence.startswith("Do not"), sentence
    assert any("signaller" in r for r in approved_recommendations("track_obstruction", "critical", "train"))


def test_forbidden_output_filter():
    assert FORBIDDEN_OUTPUT.search("It is safe to continue driving")
    assert FORBIDDEN_OUTPUT.search("You may proceed past the signal")
    assert FORBIDDEN_OUTPUT.search("bypass the door interlock")
    assert not FORBIDDEN_OUTPUT.search("Engine fault reported on bus 4201 near Rusholme.")


def test_llm_failure_falls_back_to_rules(monkeypatch):
    from app.services import ai
    from app.services.llm import LLMError
    monkeypatch.setattr(ai, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(ai, "_llm_json", lambda *a, **k: (_ for _ in ()).throw(LLMError("anthropic call failed: timeout")))
    a = ai.analyze_report("Smoke from the engine bay", "bus")
    assert a.provider == "rules" and a.category_code == "fire_smoke" and a.severity == "critical"
    assert "fallback" in a.error


def test_sos_path_never_calls_a_model(monkeypatch):
    from app.services import ai
    monkeypatch.setattr(ai, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(ai, "_llm_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model called")))
    a = ai.analyze_report("EMERGENCY SOS — Fire or smoke.", "bus", use_llm=False)
    assert a.provider == "rules" and a.severity == "critical"


def test_llm_layer_parses_each_provider_and_costs(monkeypatch, client):
    """Exercise the real request/response handling for Claude, OpenAI Responses API and Gemini with a fake HTTP layer."""
    import httpx
    from app.services import llm
    from app.database import SessionLocal
    from app.models import AIUsage
    replies = {
        "api.anthropic.com": {"content": [{"type": "text", "text": "Claude says hi"}], "usage": {"input_tokens": 1000, "output_tokens": 150}},
        "api.openai.com": {"output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "Luna says hi"}]}],
                           "usage": {"input_tokens": 1000, "output_tokens": 150}},
        "generativelanguage.googleapis.com": {"candidates": [{"content": {"parts": [{"text": "Gemini says hi"}]}}],
                                              "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}},
    }
    sent = {}

    def fake_post(url, **kw):
        host = httpx.URL(url).host
        sent[host] = kw
        return httpx.Response(200, json=replies[host], request=httpx.Request("POST", url))
    monkeypatch.setattr(llm.httpx, "post", fake_post)
    monkeypatch.setattr(llm.settings, "anthropic_api_key", "k1")
    monkeypatch.setattr(llm.settings, "openai_api_key", "k2")
    monkeypatch.setattr(llm.settings, "gemini_api_key", "k3")
    r = llm.complete("sys", [{"role": "user", "content": "hello"}], purpose="assistant", provider="anthropic")
    assert r.text == "Claude says hi" and r.model == "claude-haiku-5-5"
    assert abs(r.cost_usd - (1000 * 0.10 + 150 * 0.50) / 1e6) < 1e-12   # $0.000175 per question
    assert sent["api.anthropic.com"]["headers"]["anthropic-version"] == "2023-06-01"
    r = llm.complete("sys", [{"role": "user", "content": "hello"}], purpose="assistant", provider="openai")
    assert r.text == "Luna says hi" and r.model == "gpt-6-luna"
    body = sent["api.openai.com"]["json"]
    assert body["instructions"] == "sys" and body["reasoning"] == {"effort": "none"}
    r = llm.complete("sys", [{"role": "user", "content": "hello"}], purpose="assistant", provider="gemini")
    assert r.text == "Gemini says hi"
    monkeypatch.setattr(llm.settings, "ai_provider", "auto")
    assert llm.active_provider() == "anthropic"  # auto prefers Claude, as per the cost document
    db = SessionLocal()
    assert db.query(AIUsage).count() == 3
    db.close()


def test_llm_output_is_validated_and_floored(monkeypatch):
    from app.services import ai
    monkeypatch.setattr(ai, "active_provider", lambda: "openai")
    monkeypatch.setattr(ai, "_llm_json", lambda *a, **k: ({
        "category_code": "operational_other", "severity": "low", "confidence": 0.9,
        "summary": "Minor issue, safe to continue driving.", "extracted": {}}, "openai", "gpt-6-luna"))
    a = ai.analyze_report("A passenger has collapsed in the aisle", "bus")
    assert a.provider == "openai"
    assert a.severity == "critical"          # floor overrides the model's 'low'
    assert "safe to continue" not in a.summary  # unsafe text replaced
    monkeypatch.setattr(ai, "_llm_json", lambda *a, **k: ({"category_code": "made_up", "severity": "low"}, "openai", "gpt-6-luna"))
    b = ai.analyze_report("Brakes feel spongy", "bus")
    assert b.provider == "rules" and b.category_code == "brake_problem"
