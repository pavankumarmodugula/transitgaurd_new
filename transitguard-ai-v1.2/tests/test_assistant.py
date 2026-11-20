"""Driver AI assistant: offline answers grounded in live data, LLM path, safety guarantees, permissions."""
from app.services import assistant
from app.services.llm import LLMError, LLMResult

from conftest import web_login, BUS


def ask(client, headers, text):
    r = client.post("/api/assistant/ask", headers=headers, json={"message": text})
    assert r.status_code == 200, r.text
    return r.json()


def test_offline_answers_use_real_shift_and_reports(client, bus):
    a = ask(client, bus, "Which bus am I on today?")
    assert a["provider"] == "offline" and "4201" in a["content"] and "42" in a["content"]
    a = ask(client, bus, "What's the status of my reports?")
    assert "TG-" in a["content"]
    a = ask(client, bus, "Who do I contact in an emergency?")
    assert "999" in a["content"]
    hist = client.get("/api/assistant/history", headers=bus).json()
    assert [m["role"] for m in hist[:2]] == ["user", "assistant"] and len(hist) == 6


def test_incident_question_suggests_prefilled_report(client, bus):
    a = ask(client, bus, "The brakes feel spongy, what should I do?")
    assert any(x["href"].startswith("/driver/report?prefill=") for x in a["actions"])
    tok = web_login(client, BUS)  # prefill is shown in the report form
    assert "brakes feel spongy" in client.get("/driver/report?prefill=The%20brakes%20feel%20spongy").text


def test_emergency_message_puts_999_and_sos_first(client, bus):
    a = ask(client, bus, "A passenger has collapsed and is not breathing")
    assert a["is_emergency"] and a["content"].startswith("⚠️") and "999" in a["content"]
    assert a["actions"][0]["href"] == "tel:999" and a["actions"][1]["href"] == "/driver/sos"


def test_llm_path_gets_context_and_unsafe_reply_is_replaced(client, bus, monkeypatch):
    seen = {}

    def fake(system, history, question, user_id):
        seen["system"] = system
        return LLMResult("It is safe to continue driving past the obstruction.", "anthropic", "claude-haiku-5-5", 900, 40, 0.00011)
    monkeypatch.setattr(assistant, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(assistant, "_llm", fake)
    a = ask(client, bus, "Can I carry on past the fallen branch?")
    assert a["provider"] == "anthropic" and a["safety_filtered"] is True
    assert a["content"] == assistant.SAFE_REPLACEMENT
    assert "vehicle 4201" in seen["system"] and "STRICT SAFETY RULES" in seen["system"]


def test_llm_prohibitions_are_allowed_and_answer_returned(client, bus, monkeypatch):
    monkeypatch.setattr(assistant, "active_provider", lambda: "openai")
    monkeypatch.setattr(assistant, "_llm", lambda s, h, q, u: LLMResult("Do not bypass the door interlock. Report the fault and wait for control.", "openai", "gpt-6-luna", 800, 30, 0.0001))
    a = ask(client, bus, "Door keeps beeping, any tips?")
    assert a["safety_filtered"] is False and "Report the fault" in a["content"]


def test_llm_failure_falls_back_to_offline(client, bus, monkeypatch):
    monkeypatch.setattr(assistant, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(assistant, "_llm", lambda *a: (_ for _ in ()).throw(LLMError("anthropic call failed")))
    a = ask(client, bus, "Any weather warnings on my route?")
    assert a["provider"] == "offline" and "forecast" in a["content"].lower()


def test_assistant_permissions_and_admin_toggle(client, bus, control, admin):
    assert client.post("/api/assistant/ask", headers=control, json={"message": "hi"}).status_code == 403
    client.put("/api/admin/settings/assistant", headers=admin, json={"enabled": False})
    assert client.post("/api/assistant/ask", headers=bus, json={"message": "hi"}).status_code == 403
    client.put("/api/admin/settings/assistant", headers=admin, json={"enabled": True})
    assert client.post("/api/assistant/ask", headers=bus, json={"message": "hi"}).status_code == 200
    assert client.delete("/api/assistant/history", headers=bus).json()["ok"]
    assert client.get("/api/assistant/history", headers=bus).json() == []


def test_assistant_web_page_and_no_js_fallback(client):
    tok = web_login(client, BUS)
    assert "AI assistant" in client.get("/driver/assistant").text
    r = client.post("/driver/assistant", data={"message": "What is my route?", "csrf_token": tok})
    assert r.status_code == 200 and "Piccadilly Gardens" in r.text


def test_answers_are_grounded_in_approved_procedures(client, bus, monkeypatch):
    seen = {}

    def fake(system, history, question, user_id):
        seen["system"] = system
        return LLMResult("Per 'Passenger taken ill or injured': call 999 if serious, then press SOS.", "anthropic", "claude-haiku-5-5", 1000, 150, 0.000175)
    monkeypatch.setattr(assistant, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(assistant, "_llm", fake)
    a = ask(client, bus, "What should I do if a passenger feels unwell and faints?")
    assert "[Passenger taken ill or injured]" in seen["system"]          # retrieved procedure sent to the model
    assert seen["system"].count("(procedure id") <= 3                    # only the top matches, prompt stays small
    assert any(x["href"].startswith("/driver/procedures/") for x in a["actions"])
    assert a["cost_usd"] == 0.000175 and a["input_tokens"] == 1000 and a["model"] == "claude-haiku-5-5"


def test_model_failure_shows_plain_procedure_text(client, bus, monkeypatch):
    monkeypatch.setattr(assistant, "active_provider", lambda: "anthropic")
    monkeypatch.setattr(assistant, "_llm", lambda *a: (_ for _ in ()).throw(LLMError("down")))
    a = ask(client, bus, "What should I do about a suspicious unattended bag?")
    assert a["provider"] == "offline" and a["content"].startswith("Approved procedure — Suspicious or unattended item")
    assert "HOT protocol" in a["content"]


def test_procedure_pages(client):
    web_login(client, BUS)
    page = client.get("/driver/procedures?q=brake")
    assert page.status_code == 200 and "Suspected brake defect" in page.text
