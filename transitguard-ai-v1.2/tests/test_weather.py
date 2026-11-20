"""Weather threshold derivation and alert storage (fixture data — no network)."""
from datetime import datetime, timedelta

from sqlalchemy import select

from app.database import SessionLocal
from app.models import Notification, Route, WeatherAlert
from app.services import weather


def hourly(**over):
    times = [(datetime(2026, 11, 18, 6) + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(12)]
    base = {"time": times, "temperature_2m": [8] * 12, "precipitation": [0] * 12, "snowfall": [0] * 12,
            "wind_gusts_10m": [20] * 12, "visibility": [20000] * 12, "weather_code": [3] * 12}
    base.update(over)
    return {"hourly": base, "current": {"temperature_2m": 8, "weather_code": 3}}


def kinds(raw):
    return {w["type"]: w["severity"] for w in weather.derive_warnings(raw)}


def test_calm_weather_has_no_warnings():
    assert kinds(hourly()) == {}


def test_heavy_rain_and_flooding():
    k = kinds(hourly(precipitation=[9, 6, 5, 4, 3, 2, 1, 0, 0, 0, 0, 0]))
    assert k["heavy_rain"] == "high"
    assert k["flooding"] == "medium"


def test_wind_fog_snow_ice_and_temperatures():
    assert kinds(hourly(wind_gusts_10m=[80] + [30] * 11))["strong_wind"] == "high"
    assert kinds(hourly(visibility=[150] + [5000] * 11))["fog"] == "high"
    assert kinds(hourly(snowfall=[2.5] + [0] * 11, temperature_2m=[-1] * 12))["snow_ice"] == "high"
    assert kinds(hourly(temperature_2m=[33] * 12))["extreme_heat"] == "medium"
    assert kinds(hourly(temperature_2m=[-11] * 12))["extreme_cold"] == "high"


def test_route_alert_is_stored_once_and_notifies_driver_on_shift(client, monkeypatch):
    monkeypatch.setattr(weather, "fetch", lambda pts, hours=12: [hourly(wind_gusts_10m=[90] * 12)] * len(pts))
    db = SessionLocal()
    try:
        result = weather.poll_all_routes(db)
        assert result["created"] >= 4  # every route gets a wind warning
        assert weather.poll_all_routes(db)["created"] == 0  # deduplicated
        route = db.scalar(select(Route).where(Route.code == "42"))
        alert = db.scalar(select(WeatherAlert).where(WeatherAlert.route_id == route.id))
        assert "FORECAST" in alert.message and alert.source == "Open-Meteo forecast"
        notes = list(db.scalars(select(Notification).where(Notification.kind == "weather")))
        assert notes, "drivers on shift / control should be notified"
    finally:
        db.close()


def test_weather_unavailable_is_reported_not_faked(client, bus, monkeypatch):
    def boom(*a, **k):
        raise weather.WeatherUnavailable("down")
    monkeypatch.setattr(weather, "fetch", boom)
    r = client.get("/api/weather/current?lat=53.48&lng=-2.24", headers=bus)
    assert r.status_code == 503
