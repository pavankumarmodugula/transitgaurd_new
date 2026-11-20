"""SOS flow from the cost/approach document, AWS S3 storage and AWS SNS alerts (mocked with moto — no real AWS)."""
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from moto import mock_aws
from sqlalchemy import select

from app.database import SessionLocal
from app.models import Incident, SosDispatch, User
from app.services import objectstore, sos
from conftest import BUS, api_login, web_login

BUS2 = "bus.driver2@transitguard.demo"


def run_escalation(due_in_past=True):
    db = SessionLocal()
    try:
        if due_in_past:
            for inc in db.scalars(select(Incident).where(Incident.sos_next_check_at.is_not(None))):
                inc.sos_next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        return sos.escalate_due(db)
    finally:
        db.close()


def dispatches(incident_id):
    db = SessionLocal()
    try:
        return [(d.recipient.email if d.recipient else None, d.recipient_role, d.channel, d.stage, d.status)
                for d in db.scalars(select(SosDispatch).where(SosDispatch.incident_id == incident_id))]
    finally:
        db.close()


def test_sos_alerts_control_first_then_nearest_colleague(client, bus, control):
    with client.websocket_connect("/ws?token=" + api_login(client, BUS2)["Authorization"][7:]) as ws:
        assert ws.receive_json()["type"] == "hello"
        inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat", "latitude": 53.4565, "longitude": -2.2245}).json()
        msgs = [ws.receive_json() for _ in range(2)]
        alert = next(m for m in msgs if m["type"] == "sos_alert")
        assert alert["distance_km"] < 5 and "Respond only when stopped" in alert["speak"]
    d = dispatches(inc["id"])
    # Control: in-app + push + SMS immediately (simulated without SNS)
    assert ("control@transitguard.demo", "control", "sms", 1, "simulated") in d
    # Nearest colleague within 5 km (Amira, ~2 km): in-app + push, no SMS yet
    assert (BUS2, "colleague", "inapp", 1, "sent") in d
    assert not [x for x in d if x[0] == BUS2 and x[2] == "sms"]
    # Train driver ~11 km away is not alerted in stage 1
    assert not [x for x in d if x[0] == "train.driver@transitguard.demo"]


def test_sos_widens_with_sms_until_someone_replies(client, bus, control):
    inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "medical_emergency", "latitude": 53.4565, "longitude": -2.2245}).json()
    run_escalation()                                         # stage 2: 20 km — train driver (11 km) added, SMS fallback
    d = dispatches(inc["id"])
    assert (BUS2, "colleague", "sms", 2, "simulated") in d
    assert ("train.driver@transitguard.demo", "colleague", "sms", 2, "simulated") in d
    bus2 = api_login(client, BUS2)
    r = client.post(f"/api/incidents/{inc['id']}/sos/respond", headers=bus2, json={"response": "on_my_way", "note": "2 min away"})
    assert r.status_code == 200 and r.json()["responses"][0]["response"] == "on_my_way"
    assert r.json()["next_check_at"] is None                 # a reply stops the widening; control stays on
    assert run_escalation() == 0
    notes = client.get("/api/notifications", headers=bus).json()
    assert any("on the way" in n["title"] for n in notes)    # the driver in trouble is told help is coming


def test_only_alerted_colleagues_can_respond(client, bus, train):
    inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat", "latitude": 53.4565, "longitude": -2.2245}).json()
    r = client.post(f"/api/incidents/{inc['id']}/sos/respond", headers=train, json={"response": "on_my_way"})
    assert r.status_code == 403


def test_im_safe_cancel_is_logged_and_tells_control(client, bus, control):
    inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "fire_smoke"}).json()
    r = client.post(f"/api/incidents/{inc['id']}/sos/cancel", headers=bus, json={"note": "pressed by accident"})
    d = r.json()
    assert d["status"] == "cancelled" and "pressed by accident" in d["resolution_details"]
    assert any("cancelled" in (h["to"] or "") for h in d["history"])
    assert any("CANCELLED" in n["title"] for n in client.get("/api/notifications", headers=control).json())
    assert run_escalation() == 0
    assert client.post(f"/api/incidents/{inc['id']}/sos/cancel", headers=bus, json={}).status_code == 422


def test_sos_web_hold_page_and_cancel(client):
    tok = web_login(client, BUS)
    page = client.get("/driver/sos").text
    assert "HOLD FOR 2 SECONDS" in page and "Call control directly" in page
    r = client.post("/driver/sos", data={"category_code": "driver_threat", "csrf_token": tok}, follow_redirects=True)
    assert "Who has been alerted" in r.text and "I'm safe" in r.text
    inc_id = int(str(r.url).rsplit("/", 1)[1])
    r = client.post(f"/driver/sos/{inc_id}/cancel", data={"csrf_token": tok}, follow_redirects=True)
    assert "SOS cancelled" in r.text


def test_location_pings_need_consent_and_shift(client, bus):
    r = client.post("/api/location", headers=bus, json={"latitude": 53.45, "longitude": -2.22, "speed": 0})
    assert r.status_code == 204
    db = SessionLocal()
    u = db.scalar(select(User).where(User.email == BUS))
    u.location_consent = False
    db.commit(); db.close()
    assert client.post("/api/location", headers=bus, json={"latitude": 53.45, "longitude": -2.22}).status_code == 403


# ----------------------------------------------------------------- AWS (moto)
@pytest.fixture
def s3_backend(monkeypatch):
    with mock_aws():
        s = objectstore.settings
        monkeypatch.setattr(s, "storage_backend", "s3")
        monkeypatch.setattr(s, "s3_bucket", "tg-test-bucket")
        monkeypatch.setattr(s, "s3_region", "eu-west-2")
        monkeypatch.setattr(s, "s3_endpoint_url", "")
        monkeypatch.setattr(s, "aws_access_key_id", "testing")
        monkeypatch.setattr(s, "aws_secret_access_key", "testing")
        objectstore.get_store.cache_clear()
        from app.tools import s3_setup
        s3_setup.main([])                                    # creates + secures the bucket
        store = objectstore.get_store()
        store.applied_policy = store.client.get_bucket_policy(Bucket=store.bucket)["Policy"]
        # moto treats every request as non-HTTPS, so the HTTPS-only policy would block the mock; real AWS uses HTTPS.
        store.client.delete_bucket_policy(Bucket=store.bucket)
        assert objectstore.health_check()["ok"]
        yield store
        objectstore.get_store.cache_clear()


def test_s3_bucket_is_secured(s3_backend):
    c, b = s3_backend.client, s3_backend.bucket
    assert c.get_public_access_block(Bucket=b)["PublicAccessBlockConfiguration"]["BlockPublicAcls"] is True
    assert c.get_bucket_versioning(Bucket=b)["Status"] == "Enabled"
    rules = c.get_bucket_lifecycle_configuration(Bucket=b)["Rules"]
    gps = next(r for r in rules if r["ID"] == "expire-raw-gps")
    assert gps["Expiration"]["Days"] == 90 and gps["Filter"]["Prefix"].endswith("gps/")
    assert "aws:SecureTransport" in s3_backend.applied_policy
    assert c.get_bucket_location(Bucket=b)["LocationConstraint"] == "eu-west-2"


def test_attachments_records_and_gps_go_to_s3(client, bus, control, s3_backend):
    from test_workflows import tiny_png
    inc = client.post("/api/incidents", headers=bus, data={"description": "Tyre damage"},
                      files={"files": ("p.png", io.BytesIO(tiny_png()), "image/png")}).json()
    att = inc["attachments"][0]
    assert client.get(att["url"], headers=control).content == tiny_png()          # decrypted on the way out
    keys = [o["Key"] for o in s3_backend.client.list_objects_v2(Bucket=s3_backend.bucket)["Contents"]]
    blob_key = next(k for k in keys if "/attachments/" in k)
    raw = s3_backend.client.get_object(Bucket=s3_backend.bucket, Key=blob_key)
    assert tiny_png() not in raw["Body"].read() and raw["ServerSideEncryption"] == "AES256"  # encrypted twice
    sos_inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat", "latitude": 53.4565, "longitude": -2.2245}).json()
    from app.services.records import flush_gps, save_incident_record
    db = SessionLocal()
    save_incident_record(db, db.get(Incident, sos_inc["id"]), background=False)
    client.post("/api/location", headers=bus, json={"latitude": 53.45, "longitude": -2.22})
    assert flush_gps(db) == 1
    db.close()
    keys = [o["Key"] for o in s3_backend.client.list_objects_v2(Bucket=s3_backend.bucket)["Contents"]]
    rec_key = next(k for k in keys if k.endswith(f"{sos_inc['reference']}.json"))
    rec = json.loads(s3_backend.client.get_object(Bucket=s3_backend.bucket, Key=rec_key)["Body"].read())
    assert rec["sos"]["alerts"] and rec["severity"] == "critical"                   # one record per incident incl. who was alerted
    assert any("/gps/" in k and k.endswith(".jsonl") for k in keys)


def test_sns_sends_real_sms_when_enabled(client, bus, monkeypatch):
    with mock_aws():
        from app.services import alerts
        monkeypatch.setattr(alerts.settings, "sns_enabled", True)
        monkeypatch.setattr(alerts.settings, "aws_access_key_id", "testing")
        monkeypatch.setattr(alerts.settings, "aws_secret_access_key", "testing")
        alerts._sns.cache_clear()
        inc = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat"}).json()
        d = dispatches(inc["id"])
        assert ("control@transitguard.demo", "control", "sms", 1, "sent") in d
        sim = client.post("/api/incidents/sos", headers=bus, json={"category_code": "driver_threat", "is_simulation": True}).json()
        assert ("control@transitguard.demo", "control", "sms", 1, "simulated") in dispatches(sim["id"])  # drills never text
        alerts._sns.cache_clear()


def test_uk_phone_normalisation():
    from app.services.alerts import normalise_uk_phone
    assert normalise_uk_phone("07700 900101") == "+447700900101"
    assert normalise_uk_phone("+44 7700 900101") == "+447700900101"
    assert normalise_uk_phone("0044 7700900101") == "+447700900101"
    assert normalise_uk_phone("12") is None


def test_admin_ai_usage_and_procedures_pages(client):
    from conftest import ADMIN
    tok = web_login(client, ADMIN)
    assert "Monthly projection" in client.get("/admin/ai-usage").text
    assert "Passenger taken ill" in client.get("/admin/procedures").text
    r = client.post("/admin/procedures", data={"code": "lost_property", "title": "Lost property", "body": "Hand items to the depot office.",
                                                "transport_type": "all", "is_active": "1", "csrf_token": tok}, follow_redirects=True)
    assert "Procedure &#39;Lost property&#39; saved" in r.text or "Lost property" in r.text
