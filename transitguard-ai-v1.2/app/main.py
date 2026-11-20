"""TransitGuard AI — FastAPI application entry point."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from .api import admin as api_admin
from .api import assistant as api_assistant
from .api import auth as api_auth
from .api import driver as api_driver
from .api import incidents as api_incidents
from .api import misc as api_misc
from .config import get_settings
from .database import SessionLocal, engine
from .security import LoginRequired
from .services import weather
from .web import admin_pages, auth_pages, control_pages, driver_pages
from .web.common import render_error
from .ws import manager

settings = get_settings()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("transitguard")
STATIC = Path(__file__).parent / "static"


async def weather_loop() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            def _poll():
                db = SessionLocal()
                try:
                    return weather.poll_all_routes(db)
                finally:
                    db.close()
            result = await asyncio.to_thread(_poll)
            log.info("Weather poll: %s new alerts, errors=%s", result["created"], result["errors"])
        except Exception as exc:
            log.warning("Weather poll failed: %s", exc)
        await asyncio.sleep(max(1, settings.weather_poll_minutes) * 60)


def _startup_housekeeping() -> None:
    """Seed approved procedures on existing databases and optionally sign everyone out on restart."""
    from sqlalchemy import update as sa_update
    from .models import UserSession
    from .services.procedures import seed_defaults
    db = SessionLocal()
    try:
        try:
            added = seed_defaults(db)
            if added:
                log.info("Added %s default approved procedures", added)
        except Exception as exc:  # table may not exist before migrations
            db.rollback()
            log.warning("Could not seed procedures (run migrations?): %s", exc)
        if settings.sessions_reset_on_startup:
            db.execute(sa_update(UserSession).where(UserSession.revoked.is_(False)).values(revoked=True))
            db.commit()
            log.info("SESSIONS_RESET_ON_STARTUP: all users signed out")
    finally:
        db.close()


async def sos_loop() -> None:
    """Widens unanswered SOS alerts (plain code, no AI). Runs every 10 seconds."""
    from .services import sos

    def _tick():
        db = SessionLocal()
        try:
            return sos.escalate_due(db)
        finally:
            db.close()
    while True:
        try:
            await asyncio.to_thread(_tick)
        except Exception as exc:
            log.warning("SOS escalation loop error: %s", exc)
        await asyncio.sleep(10)


async def housekeeping_loop() -> None:
    """Every 10 minutes: archive GPS pings to storage, archive yesterday's audit log, expire old local GPS."""
    from .services.records import housekeeping
    await asyncio.sleep(20)
    while True:
        def _run():
            db = SessionLocal()
            try:
                return housekeeping(db)
            finally:
                db.close()
        try:
            r = await asyncio.to_thread(_run)
            if r.get("gps_flushed") or r.get("audit_archived"):
                log.info("Storage housekeeping: %s", r)
        except Exception as exc:
            log.warning("Housekeeping failed: %s", exc)
        await asyncio.sleep(600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    manager.loop = asyncio.get_running_loop()
    if settings.database_url.startswith("sqlite"):
        # Quick-start mode: bring an older database up to date (PostgreSQL uses Alembic migrations).
        from .database import sqlite_sync_schema
        added = sqlite_sync_schema()
        if added:
            log.info("Updated quick-start database, added columns: %s", ", ".join(added))
    _startup_housekeeping()
    tasks = [asyncio.create_task(sos_loop()), asyncio.create_task(housekeeping_loop())]
    if settings.weather_background_enabled:
        tasks.append(asyncio.create_task(weather_loop()))
    log.info("TransitGuard AI version %s starting (folder: %s)", settings.app_version, Path(__file__).resolve().parent.parent)
    if settings.secret_key.startswith("change-me") and settings.environment == "production":
        log.error("SECRET_KEY is the default value — set a strong secret before deploying!")
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="TransitGuard AI", version=settings.app_version, lifespan=lifespan,
              description="Driver safety, emergency and incident reporting for bus and train operations. "
                          "AI output is advisory only; approved operator procedures always take priority.")

app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(self), microphone=(self), camera=(self)")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob: https://*.tile.openstreetmap.org; media-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'")
    if settings.environment == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# ---------- error handling: JSON for /api, friendly pages for the web UI ----------
@app.exception_handler(LoginRequired)
async def login_required(request: Request, exc: LoginRequired):
    nxt = request.url.path
    return RedirectResponse(f"/login?next={nxt}", status_code=303)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/") or request.url.path.startswith("/ws"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
    return render_error(request, exc.status_code, str(exc.detail))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/"):
        errs = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]
        return JSONResponse({"detail": errs}, status_code=422)
    return render_error(request, 422, "Some form fields were missing or invalid. Please go back and check your input.")


# ---------- routes ----------
for r in (api_auth.router, api_driver.router, api_incidents.router, api_misc.router, api_admin.router, api_assistant.router):
    app.include_router(r)
app.include_router(api_misc.ws_router)
for r in (auth_pages.router, driver_pages.router, control_pages.router, admin_pages.router):
    app.include_router(r)

app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC / "js" / "sw.js", media_type="application/javascript", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/api/health", tags=["system"])
def health():
    db_ok = True
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    from .services.ai import active_provider
    return {"status": "ok" if db_ok else "degraded", "version": settings.app_version, "database": db_ok, "ai_provider": active_provider(),
            "weather": weather.status()}
