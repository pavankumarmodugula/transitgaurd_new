"""End-to-end workflows from the specification (Scenarios 1–4), security and admin."""
import io
import struct
import zlib

from conftest import ADMIN, BUS, CONTROL, web_login


def tiny_png() -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"\x00\xff\x00\x00"
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ---------------- Scenario 1: bus breakdown ----------------
def test_scenario_bus_breakdown(client, bus, control):
    with client.websocket_connect("/ws?token=" + control["Authorization"][7:]) as ws:
        assert ws.receive_json()["type"] == "hello"
        r = client.post("/api/incidents", headers=bus, data={"description": "My bus engine has stopped working.", "latitude": "53.45", "longitude": "-2.22"})
        assert r.status_code == 201, r.text
        inc = r.json()
        assert inc["category"] == "vehicle_breakdown" and inc["status"] == "open"
        assert inc["vehicle"] == "4201" and inc["route"] == "42"  # taken from the active shift
        assert inc["latitude"] == 53.45
        # control room receives notification + incident event in real time
        types = {ws.receive_json()["type"] for _ in range(2)}
        assert types == {"notification", "incident"}

    listing = client.get("/api/incidents?active_only=true", headers=control).json()
    assert any(i["id"] == inc["id"] for i in listing)

    r = client.post(f"/api/incidents/{inc['id']}/assign", headers=control, json={"team": "Bus Maintenance", "notes": "Recovery dispatched"})
    assert r.json()["status"] == "assigned"
    r = client.patch(f"/api/incidents/{inc['id']}/status", headers=control, json={"status": "resolved"})
    assert r.status_code == 422  # resolution details required
    r = client.patch(f"/api/incidents/{inc['id']}/status", headers=control,
                     json={"status": "resolved", "resolution_details": "Towed to depot"})
    assert r.json()["status"] == "resolved"
    statuses = [h["to"] for h in r.json()["history"]]
    assert statuses[0] == "open" and "assigned" in statuses and statuses[-1] == "resolved"

    notes = client.get("/api/notifications", headers=bus).json()
    assert any("Bus Maintenance" in n["title"] for n in notes)  # driver received the response
    assert any("Resolved" in n["title"] for n in notes)


# ---------------- Scenario 3: train passenger emergency ----------------
def test_scenario_train_emergency(client, train, control):
    r = client.post("/api/incidents", headers=train, data={"description": "A passenger has collapsed in coach B"})
    inc = r.json()
    assert inc["severity"] == "critical" and inc["category"] == "medical_emergency"
    assert any("999" in rec for rec in inc["recommendations"])
    assert any("signaller" in rec for rec in inc["recommendations"])
    r = client.post(f"/api/incidents/{inc['id']}/message", headers=control,
                    json={"title": "Paramedics en route", "body": "Hold at the platform. BTP and ambulance informed."})
    assert r.status_code == 200
    assert any(n["kind"] == "instruction" for n in client.get("/api/notifications", headers=train).json())


# ---------------- Scenario 4: track obstruction stays active ----------------
def test_scenario_track_obstruction(client, train, control):
    inc = client.post("/api/incidents", headers=train, data={"description": "Obstruction ahead on the line, tree across both tracks"}).json()
    assert inc["severity"] == "critical" and inc["category"] == "track_obstruction"
    assert inc["assigned_team"] is None
    r = client.patch(f"/api/incidents/{inc['id']}/status", headers=control, json={"status": "closed", "resolution_details": "x"})
    assert r.status_code == 422  # cannot close without resolving first
    assert client.get(f"/api/incidents/{inc['id']}", headers=control).json()["status"] == "open"


# ---------------- SOS ----------------
def test_sos_is_always_critical(client, bus, control):
    r = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat", "latitude": 53.48, "longitude": -2.24})
    inc = r.json()
    assert r.status_code == 201 and inc["is_sos"] and inc["severity"] == "critical"
    assert inc["title"].startswith("SOS")
    notes = client.get("/api/notifications?unread_only=true", headers=control).json()
    assert any(n["kind"] == "sos" for n in notes)


def test_sos_web_flow(client):
    token = web_login(client, BUS)
    page = client.get("/driver/sos")
    assert "Call 999" in page.text
    r = client.post("/driver/sos", data={"category_code": "medical_emergency", "csrf_token": token, "is_simulation": "1"}, follow_redirects=True)
    assert r.status_code == 200 and "SOS sent" in r.text and "Simulation" in r.text


# ---------------- image report, attachments ----------------
def test_image_report_encrypted_and_access_controlled(client, bus, train, control):
    files = {"files": ("photo.png", io.BytesIO(tiny_png()), "image/png")}
    inc = client.post("/api/incidents", headers=bus, data={"description": "Tyre damage nearside rear"}, files=files).json()
    att = inc["attachments"][0]
    assert att["kind"] == "image"
    assert client.get(att["url"], headers=control).content == tiny_png()
    assert client.get(att["url"], headers=train).status_code == 404  # other drivers cannot see it
    bad = {"files": ("evil.png", io.BytesIO(b"<script>"), "image/png")}
    assert client.post("/api/incidents", headers=bus, data={"description": "x"}, files=bad).status_code == 422


# ---------------- override & RBAC ----------------
def test_human_override_recorded(client, bus, control):
    inc = client.post("/api/incidents", headers=bus, data={"description": "Bus is overcrowded"}).json()
    r = client.post(f"/api/incidents/{inc['id']}/override", headers=control, json={"severity": "high", "reason": "Crush risk at stop"})
    d = r.json()
    assert d["severity"] == "high" and d["severity_overridden"]
    assert d["analyses"][-1]["provider"] == "human-override"


def test_role_permissions(client, bus, control):
    assert client.get("/api/admin/users", headers=bus).status_code == 403
    assert client.get("/api/admin/users", headers=control).status_code == 403
    assert client.post("/api/incidents/1/assign", headers=bus, json={"team": "x"}).status_code == 403
    assert client.get("/api/incidents").status_code == 401


def test_driver_only_sees_own_incidents(client, bus, train):
    mine = client.post("/api/incidents", headers=bus, data={"description": "Door fault"}).json()
    assert client.get(f"/api/incidents/{mine['id']}", headers=train).status_code == 404
    assert all(i["driver"] == "Dan Clarke" for i in client.get("/api/incidents", headers=bus).json())


def test_csrf_required_for_cookie_auth(client):
    web_login(client, BUS)
    r = client.post("/api/incidents", data={"description": "test"})
    assert r.status_code == 403
    r = client.post("/driver/report", data={"description": "x", "stopped_ack": "1", "csrf_token": "wrong"})
    assert r.status_code == 403


def test_location_not_stored_without_consent(client, admin):
    from app.database import SessionLocal
    from app.models import User
    db = SessionLocal()
    u = db.query(User).filter_by(email=BUS).one()
    u.location_consent = False
    db.commit(); db.close()
    from conftest import api_login
    h = api_login(client, BUS)
    inc = client.post("/api/incidents", headers=h, data={"description": "Brake warning light", "latitude": "53.4", "longitude": "-2.2"}).json()
    assert inc["latitude"] is None


def test_login_rate_limited(client):
    for _ in range(10):
        client.post("/api/auth/login", json={"email": BUS, "password": "wrong-password"})
    assert client.post("/api/auth/login", json={"email": BUS, "password": "wrong-password"}).status_code == 429


def test_logout_revokes_token(client, bus):
    assert client.post("/api/auth/logout", headers=bus).status_code == 200
    assert client.get("/api/auth/me", headers=bus).status_code == 401


# ---------------- web forms end to end ----------------
def test_web_report_assign_resolve(client):
    tok = web_login(client, BUS)
    r = client.post("/driver/report", data={"description": "Brakes feel spongy", "category_code": "", "stopped_ack": "1", "csrf_token": tok, "kind": "vehicle"}, follow_redirects=False)
    assert r.status_code == 303 and "/driver/incidents/" in r.headers["location"]
    inc_id = int(r.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/driver/incidents/{inc_id}")
    assert "AI-generated" in page.text and "Brake problem" in page.text
    client.cookies.clear()
    tok = web_login(client, CONTROL)
    assert "Brake problem" in client.get("/control").text
    r = client.post(f"/control/incidents/{inc_id}/assign", data={"team": "Bus Maintenance", "csrf_token": tok}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post(f"/control/incidents/{inc_id}/status", data={"status": "resolved", "resolution_details": "Brakes adjusted", "csrf_token": tok}, follow_redirects=True)
    assert "Status updated" in r.text


def test_report_requires_stopped_confirmation(client):
    tok = web_login(client, BUS)
    r = client.post("/driver/report", data={"description": "x", "csrf_token": tok}, follow_redirects=True)
    assert "safely stopped" in r.text


# ---------------- registration, admin ----------------
def test_registration_requires_admin_approval(client, admin):
    r = client.post("/api/auth/register", json={"email": "new.driver@example.com", "full_name": "New Driver", "password": "LongPassw0rd!",
                                                "employee_number": "BUS-9999", "transport_type": "bus"})
    assert r.status_code == 201
    assert client.post("/api/auth/login", json={"email": "new.driver@example.com", "password": "LongPassw0rd!"}).status_code == 403
    uid = r.json()["user_id"]
    client.patch(f"/api/admin/users/{uid}", headers=admin, json={"is_active": True})
    assert client.post("/api/auth/login", json={"email": "new.driver@example.com", "password": "LongPassw0rd!"}).status_code == 200


def test_admin_manages_fleet_routes_categories_settings(client, admin):
    assert client.post("/api/admin/vehicles", headers=admin, json={"fleet_number": "9001", "transport_type": "bus"}).status_code == 201
    assert client.post("/api/admin/vehicles", headers=admin, json={"fleet_number": "9001", "transport_type": "bus"}).status_code == 409
    r = client.post("/api/admin/routes", headers=admin, json={"code": "X1", "name": "Test express", "transport_type": "bus",
                                                             "waypoints": [[53.4, -2.2, "A"], [53.5, -2.3, "B"]]})
    assert r.status_code == 201
    r = client.post("/api/admin/categories", headers=admin, json={"code": "graffiti", "name": "Graffiti / vandalism", "default_severity": "low"})
    assert r.status_code == 201
    r = client.put("/api/admin/settings/notifications", headers=admin, json={"email_enabled": True, "bogus": 1})
    assert r.json()["email_enabled"] is True and "bogus" not in r.json()
    assert client.get("/api/admin/audit", headers=admin).json()[0]["action"] == "admin.settings"
    csv_text = client.get("/api/admin/reports/incidents.csv?include_simulation=true", headers=admin).text
    assert csv_text.startswith("reference,") and "TG-" in csv_text


# ---------------- simulation & analytics ----------------
def test_simulation_scenarios_are_flagged(client, control):
    for sc in ("bus_breakdown", "train_emergency", "track_obstruction"):
        r = client.post("/api/simulation/run", headers=control, json={"scenario": sc})
        assert r.status_code == 200, r.text
        inc = client.get(f"/api/incidents/{r.json()['incident_id']}", headers=control).json()
        assert inc["is_simulation"] is True
    r = client.post("/api/simulation/run", headers=control, json={"scenario": "severe_weather"})
    assert r.json()["weather_alerts_created"] >= 4
    alerts = client.get("/api/weather/alerts", headers=control).json()
    assert alerts and all(a["is_simulation"] for a in alerts)
    s = client.get("/api/analytics/summary?include_simulation=false", headers=control).json()
    assert s["total"] == 0
    r = client.post("/api/simulation/clear", headers=control)
    assert r.json()["incidents_removed"] >= 3
    assert client.get("/api/weather/alerts", headers=control).json() == []
