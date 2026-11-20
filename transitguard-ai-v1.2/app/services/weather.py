"""Weather intelligence using the Open-Meteo forecast API (no key required).

Warnings are *derived from forecast data* using transport-relevant thresholds.
They are always labelled as forecasts, separate from driver-verified incidents.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import SEVERITY_RANK, Driver, Route, Shift, WeatherAlert
from .ai import explain_weather
from .notify import control_room_user_ids, notify_users
from .settings_store import get_setting

log = logging.getLogger("transitguard.weather")
settings = get_settings()

WEATHER_CODES = {0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Depositing rime fog",
                 51: "Light drizzle", 53: "Drizzle", 55: "Dense drizzle", 56: "Freezing drizzle", 57: "Dense freezing drizzle",
                 61: "Slight rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Heavy freezing rain",
                 71: "Slight snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Rain showers", 81: "Heavy rain showers",
                 82: "Violent rain showers", 85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
                 96: "Thunderstorm with hail", 99: "Severe thunderstorm with hail"}

TITLES = {"heavy_rain": "Heavy rain", "flooding": "Flood risk", "strong_wind": "Strong winds", "snow_ice": "Snow / ice",
          "fog": "Fog / low visibility", "extreme_heat": "Extreme heat", "extreme_cold": "Extreme cold"}

CURRENT_VARS = "temperature_2m,apparent_temperature,precipitation,rain,snowfall,weather_code,wind_speed_10m,wind_gusts_10m,visibility,relative_humidity_2m"
HOURLY_VARS = "temperature_2m,precipitation,snowfall,wind_gusts_10m,visibility,weather_code"

_cache: dict[str, tuple[float, list[dict]]] = {}
_status = {"ok": None, "last_success": None, "last_error": None}


class WeatherUnavailable(Exception):
    pass


def status() -> dict:
    return dict(_status)


def fetch(points: list[tuple[float, float]], hours: int = 12) -> list[dict]:
    key = ";".join(f"{lat:.2f},{lng:.2f}" for lat, lng in points) + f":{hours}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    params = {"latitude": ",".join(f"{p[0]:.4f}" for p in points), "longitude": ",".join(f"{p[1]:.4f}" for p in points),
              "current": CURRENT_VARS, "hourly": HOURLY_VARS, "forecast_hours": hours, "timezone": "Europe/London",
              "wind_speed_unit": "kmh"}
    try:
        r = httpx.get(settings.weather_api_base, params=params, timeout=12)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        _status.update(ok=False, last_error=f"{type(exc).__name__}: {exc}"[:300])
        raise WeatherUnavailable(str(exc)) from exc
    result = data if isinstance(data, list) else [data]
    _cache[key] = (time.time(), result)
    _status.update(ok=True, last_success=datetime.now(timezone.utc).isoformat(), last_error=None)
    return result


def describe_current(raw: dict) -> dict:
    c = raw.get("current", {})
    return {"time": c.get("time"), "temperature_c": c.get("temperature_2m"), "feels_like_c": c.get("apparent_temperature"),
            "precipitation_mm": c.get("precipitation"), "snowfall_cm": c.get("snowfall"), "wind_kmh": c.get("wind_speed_10m"),
            "gusts_kmh": c.get("wind_gusts_10m"), "visibility_m": c.get("visibility"), "humidity": c.get("relative_humidity_2m"),
            "weather_code": c.get("weather_code"), "description": WEATHER_CODES.get(c.get("weather_code"), "Unknown"),
            "latitude": raw.get("latitude"), "longitude": raw.get("longitude")}


def derive_warnings(raw: dict) -> list[dict]:
    """Apply transport thresholds to the hourly forecast window."""
    h = raw.get("hourly", {})
    times = h.get("time", [])
    if not times:
        return []

    def series(name):
        return [v if v is not None else 0 for v in h.get(name, [])]

    precip, snow, gusts, temp = series("precipitation"), series("snowfall"), series("wind_gusts_10m"), series("temperature_2m")
    vis = [v for v in h.get("visibility", []) if v is not None]
    out: list[dict] = []

    def add(kind, sev, details, idxs):
        idxs = idxs or [0]
        out.append({"type": kind, "severity": sev, "title": TITLES[kind], "details": details,
                    "valid_from": times[min(idxs)], "valid_to": times[max(idxs)]})

    max_p = max(precip, default=0)
    if max_p >= 4:
        add("heavy_rain", "high" if max_p >= 8 else "medium", f"up to {max_p:.1f} mm/h", [i for i, v in enumerate(precip) if v >= 4])
    total_p = sum(precip)
    if total_p >= 20:
        add("flooding", "high" if total_p >= 40 else "medium", f"{total_p:.0f} mm expected over {len(times)} h", list(range(len(times))))
    max_g = max(gusts, default=0)
    if max_g >= 55:
        add("strong_wind", "high" if max_g >= 75 else "medium", f"gusts up to {max_g:.0f} km/h", [i for i, v in enumerate(gusts) if v >= 55])
    max_s = max(snow, default=0)
    icy = [i for i, t in enumerate(temp) if t <= 0 and (precip[i] > 0 or (i < len(snow) and snow[i] > 0))]
    if max_s > 0 or icy:
        sev = "high" if max_s >= 2 else "medium"
        add("snow_ice", sev, f"snowfall up to {max_s:.1f} cm/h" if max_s > 0 else "sub-zero temperatures with precipitation",
            [i for i, v in enumerate(snow) if v > 0] or icy)
    if vis:
        min_v = min(vis)
        if min_v < 1000:
            add("fog", "high" if min_v < 200 else "medium", f"visibility down to {min_v:.0f} m",
                [i for i, v in enumerate(h.get("visibility", [])) if v is not None and v < 1000])
    max_t, min_t = max(temp, default=0), min(temp, default=0)
    if max_t >= 30:
        add("extreme_heat", "high" if max_t >= 35 else "medium", f"up to {max_t:.0f}°C", [i for i, v in enumerate(temp) if v >= 30])
    if min_t <= -5:
        add("extreme_cold", "high" if min_t <= -10 else "medium", f"down to {min_t:.0f}°C", [i for i, v in enumerate(temp) if v <= -5])
    return out


def route_points(route: Route) -> list[tuple[float, float, str]]:
    wps = route.waypoints or []
    if not wps:
        return []
    picks = [wps[0], wps[len(wps) // 2], wps[-1]] if len(wps) >= 3 else wps
    seen, pts = set(), []
    for w in picks:
        k = (round(w[0], 2), round(w[1], 2))
        if k not in seen:
            seen.add(k)
            pts.append((float(w[0]), float(w[1]), str(w[2]) if len(w) > 2 else ""))
    return pts


def route_weather(route: Route) -> dict:
    pts = route_points(route)
    if not pts:
        return {"route": route.code, "points": [], "warnings": []}
    raws = fetch([(p[0], p[1]) for p in pts])
    points, worst = [], {}
    for (lat, lng, name), raw in zip(pts, raws):
        warns = derive_warnings(raw)
        points.append({"name": name or f"{lat:.3f}, {lng:.3f}", "latitude": lat, "longitude": lng,
                       "current": describe_current(raw), "warnings": warns})
        for w in warns:
            if w["type"] not in worst or SEVERITY_RANK[w["severity"]] > SEVERITY_RANK[worst[w["type"]]["severity"]]:
                worst[w["type"]] = w
    return {"route": route.code, "points": points, "warnings": list(worst.values())}


def _parse(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        from zoneinfo import ZoneInfo
        dt = dt.replace(tzinfo=ZoneInfo("Europe/London"))
    return dt.astimezone(timezone.utc)


def store_route_alert(db: Session, route: Route, w: dict, *, source: str = "Open-Meteo forecast",
                      is_simulation: bool = False) -> WeatherAlert | None:
    """Create an alert if not already stored (dedupe per route/type/6-hour block). Notifies drivers on shift."""
    vf, vt = _parse(w["valid_from"]), _parse(w["valid_to"]) + timedelta(hours=1)
    block = vf.strftime("%Y%m%d") + str(vf.hour // 6)
    key = f"{'sim' if is_simulation else 'fc'}:{route.id}:{w['type']}:{block}"
    if db.scalar(select(WeatherAlert).where(WeatherAlert.dedupe_key == key)):
        return None
    msg = explain_weather(w["type"], w["severity"], w["details"], route.transport_type)
    wp = route.waypoints[len(route.waypoints) // 2] if route.waypoints else [None, None]
    alert = WeatherAlert(route_id=route.id, alert_type=w["type"], severity=w["severity"],
                         title=f"{w['title']} — {route.code} {route.name}", message=msg, source=source, dedupe_key=key,
                         latitude=wp[0], longitude=wp[1], valid_from=vf, valid_to=vt, data=w, is_simulation=is_simulation)
    db.add(alert)
    db.commit()

    cfg = get_setting(db, "notifications")
    if cfg.get("notify_drivers_weather", True) and SEVERITY_RANK[w["severity"]] >= SEVERITY_RANK.get(cfg.get("weather_min_severity", "medium"), 1):
        driver_uids = list(db.scalars(select(Driver.user_id).join(Shift, Shift.driver_id == Driver.id)
                                      .where(Shift.route_id == route.id, Shift.ended_at.is_(None))))
        prefix = "[SIMULATION] " if is_simulation else ""
        notify_users(db, driver_uids + control_room_user_ids(db), kind="weather", title=prefix + alert.title, body=msg,
                     severity=w["severity"], is_simulation=is_simulation)
    return alert


def poll_all_routes(db: Session) -> dict:
    created, errors = 0, []
    for route in db.scalars(select(Route).where(Route.is_active.is_(True))):
        try:
            data = route_weather(route)
        except WeatherUnavailable as exc:
            errors.append(f"{route.code}: {exc}")
            break  # provider down — don't hammer it
        for w in data["warnings"]:
            if store_route_alert(db, route, w):
                created += 1
    return {"created": created, "errors": errors, "status": status()}


def active_alerts(db: Session, route_id: int | None = None, include_simulation: bool = True) -> list[WeatherAlert]:
    now = datetime.now(timezone.utc)
    q = select(WeatherAlert).where(WeatherAlert.valid_to >= now).order_by(WeatherAlert.valid_from)
    if route_id:
        q = q.where(WeatherAlert.route_id == route_id)
    if not include_simulation:
        q = q.where(WeatherAlert.is_simulation.is_(False))
    return list(db.scalars(q))
