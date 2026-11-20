"""Seed the database with pilot demo data.

Usage:  python -m app.seed            (idempotent: skips if already seeded)
        python -m app.seed --reset    (drop all data first — development only)
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from .catalog import DEFAULT_CATEGORIES
from .database import Base, SessionLocal, engine
from .models import Driver, DriverLocation, Incident, IncidentCategory, IncidentStatusHistory, Notification, Route, Shift, User, Vehicle
from .security import hash_password
from .services import incidents as svc

DEMO_PASSWORDS = {
    "admin@transitguard.demo": "Demo!Admin2026",
    "control@transitguard.demo": "Demo!Control2026",
    "bus.driver@transitguard.demo": "Demo!Bus2026",
    "train.driver@transitguard.demo": "Demo!Train2026",
    "bus.driver2@transitguard.demo": "Demo!Bus2026b",
}

ROUTES = [
    ("42", "Piccadilly Gardens – Didsbury Village", "bus", "Manchester city centre to Didsbury via Oxford Road and Fallowfield",
     [[53.4808, -2.2364, "Piccadilly Gardens"], [53.4740, -2.2410, "Oxford Road"], [53.4560, -2.2240, "Rusholme"],
      [53.4430, -2.2190, "Fallowfield"], [53.4167, -2.2310, "Didsbury Village"]]),
    ("86", "Piccadilly Gardens – Chorlton", "bus", "City centre to Chorlton via Hulme and Whalley Range",
     [[53.4808, -2.2364, "Piccadilly Gardens"], [53.4680, -2.2500, "Hulme"], [53.4520, -2.2650, "Whalley Range"],
      [53.4420, -2.2770, "Chorlton"]]),
    ("MAN-LDS", "Manchester Piccadilly – Leeds", "train", "Trans-Pennine line via Stalybridge, Marsden and Huddersfield",
     [[53.4774, -2.2309, "Manchester Piccadilly"], [53.4846, -2.0626, "Stalybridge"], [53.6031, -1.9300, "Marsden"],
      [53.6484, -1.7847, "Huddersfield"], [53.6919, -1.6329, "Dewsbury"], [53.7953, -1.5480, "Leeds"]]),
    ("MAN-LIV", "Manchester Oxford Road – Liverpool Lime Street", "train", "Cheshire Lines route via Warrington Central",
     [[53.4740, -2.2420, "Manchester Oxford Road"], [53.3925, -2.5800, "Warrington Central"], [53.3787, -2.7330, "Widnes"],
      [53.4074, -2.9778, "Liverpool Lime Street"]]),
]

VEHICLES = [
    ("4201", "bus", "Alexander Dennis Enviro400 MMC", "MX72 TGA", "Hyde Road depot"),
    ("4202", "bus", "Alexander Dennis Enviro400 MMC", "MX72 TGB", "Hyde Road depot"),
    ("4310", "bus", "Yutong E12 (battery electric)", "MX23 TGE", "Queens Road depot"),
    ("185101", "train", "Class 185 Desiro (3-car DMU)", None, "Ardwick TMD"),
    ("185102", "train", "Class 185 Desiro (3-car DMU)", None, "Ardwick TMD"),
    ("331105", "train", "Class 331 Civity (EMU)", None, "Allerton TMD"),
]

SAMPLES = [  # (driver, text, days_ago, final_status, team, resolution, lat, lng)
    ("bus", "My bus engine has stopped working at the stop on Wilmslow Road near Rusholme. Passengers transferred to the next service.",
     6, "resolved", "Bus Maintenance", "Recovery vehicle attended; bus towed to depot. Passengers transferred.", 53.4560, -2.2240),
    ("bus", "There is an accident blocking the road near the Oxford Road junction, two cars involved, police on scene.",
     4, "resolved", "Network Operations", "Diversion via Upper Brook Street issued for 90 minutes; road reopened.", 53.4745, -2.2405),
    ("train", "The train doors are not closing on coach B at Huddersfield, door fault light showing.",
     3, "resolved", "Fleet Maintenance", "Fitter attended at Huddersfield; door isolated by fitter under procedure and unit taken out of service at Leeds.", 53.6484, -1.7847),
    ("bus", "Unattended rucksack left on the upper deck, nobody claims it.", 2, "closed", "Security & Police Liaison",
     "Assessed under HOT protocol by police; lost property, item removed.", 53.4430, -2.2190),
    ("train", "Heavy standing water next to the line approaching Warrington Central, close to rail level.", 1, "in_progress",
     "Network Rail Infrastructure", None, 53.3925, -2.5800),
    ("bus", "Wheelchair ramp is not deploying at the rear door.", 0, "assigned", "Bus Maintenance", None, 53.4808, -2.2364),
    ("bus", "Passenger being aggressive and shouting at other passengers on the lower deck.", 0, "open", None, None, 53.4680, -2.2500),
]


def seed(reset: bool = False) -> None:
    if reset:
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)  # no-op on a migrated database
    from .database import sqlite_sync_schema
    sqlite_sync_schema()
    db = SessionLocal()
    try:
        if db.scalar(select(User).where(User.email == "admin@transitguard.demo")):
            print("Database already seeded — skipping. Use --reset to rebuild (development only).")
            return

        for i, (code, name, group, tt, sev, team, is_sos, guidance) in enumerate(DEFAULT_CATEGORIES):
            db.add(IncidentCategory(code=code, name=name, group=group, transport_type=tt, default_severity=sev, team=team,
                                    is_sos=is_sos, guidance=guidance, sort_order=i))

        admin = User(email="admin@transitguard.demo", full_name="Alex Morgan (Admin)", role="admin",
                     password_hash=hash_password(DEMO_PASSWORDS["admin@transitguard.demo"]))
        control = User(email="control@transitguard.demo", full_name="Priya Shah (Control Room)", role="control",
                       password_hash=hash_password(DEMO_PASSWORDS["control@transitguard.demo"]), phone="07700 900000")
        # Phone numbers are from Ofcom's reserved drama range (07700 900xxx) — never real people.
        bus_u = User(email="bus.driver@transitguard.demo", full_name="Dan Clarke", role="driver", location_consent=True,
                     phone="07700 900101", password_hash=hash_password(DEMO_PASSWORDS["bus.driver@transitguard.demo"]))
        train_u = User(email="train.driver@transitguard.demo", full_name="Sarah Evans", role="driver", location_consent=True,
                       phone="07700 900102", password_hash=hash_password(DEMO_PASSWORDS["train.driver@transitguard.demo"]))
        bus2_u = User(email="bus.driver2@transitguard.demo", full_name="Amira Khan", role="driver", location_consent=True,
                      phone="07700 900103", password_hash=hash_password(DEMO_PASSWORDS["bus.driver2@transitguard.demo"]))
        db.add_all([admin, control, bus_u, train_u, bus2_u])
        db.flush()
        bus_d = Driver(user_id=bus_u.id, employee_number="BUS-1042", transport_type="bus", depot="Hyde Road depot", licence_number="PCV D-1042")
        train_d = Driver(user_id=train_u.id, employee_number="RAIL-2087", transport_type="train", depot="Manchester Piccadilly")
        bus2_d = Driver(user_id=bus2_u.id, employee_number="BUS-1077", transport_type="bus", depot="Hyde Road depot")
        db.add_all([bus_d, train_d, bus2_d])

        routes = {}
        for code, name, tt, desc, wps in ROUTES:
            routes[code] = Route(code=code, name=name, transport_type=tt, description=desc, waypoints=wps)
            db.add(routes[code])
        vehicles = {}
        for fleet, tt, model, reg, depot in VEHICLES:
            vehicles[fleet] = Vehicle(fleet_number=fleet, transport_type=tt, model=model, registration=reg, depot=depot)
            db.add(vehicles[fleet])
        db.flush()

        now = datetime.now(timezone.utc)
        bus_shift = Shift(driver_id=bus_d.id, vehicle_id=vehicles["4201"].id, route_id=routes["42"].id, transport_type="bus",
                          shift_reference="EARLY-42-03", started_at=now - timedelta(hours=2))
        train_shift = Shift(driver_id=train_d.id, vehicle_id=vehicles["185101"].id, route_id=routes["MAN-LDS"].id,
                            transport_type="train", shift_reference="1E47 diagram 12", started_at=now - timedelta(hours=1))
        bus2_shift = Shift(driver_id=bus2_d.id, vehicle_id=vehicles["4202"].id, route_id=routes["86"].id, transport_type="bus",
                           shift_reference="EARLY-86-01", started_at=now - timedelta(hours=3))
        db.add_all([bus_shift, train_shift, bus2_shift])
        # Last-known positions (normally sent by the app every 30 s while on shift, with consent)
        db.add_all([DriverLocation(user_id=bus_u.id, latitude=53.4560, longitude=-2.2240, updated_at=now),
                    DriverLocation(user_id=bus2_u.id, latitude=53.4680, longitude=-2.2500, updated_at=now),
                    DriverLocation(user_id=train_u.id, latitude=53.4846, longitude=-2.0626, updated_at=now)])
        db.commit()

        # Sample incidents — flagged as simulation/demo data so they can never be mistaken for real events.
        for who, text, days_ago, final, team, resolution, lat, lng in SAMPLES:
            user = bus_u if who == "bus" else train_u
            db.refresh(user)
            inc = svc.create_incident(db, user=user, description=text, source="text", latitude=lat, longitude=lng, is_simulation=True)
            created = now - timedelta(days=days_ago, hours=1 + days_ago)
            inc.created_at = created
            db.execute(update(IncidentStatusHistory).where(IncidentStatusHistory.incident_id == inc.id).values(created_at=created))
            db.commit()
            if final != "open":
                svc.assign(db, inc, control, team, control.id, "Demo assignment")
            if final == "in_progress":
                svc.change_status(db, inc, control, "in_progress", "Team on site")
            if final in ("resolved", "closed"):
                svc.change_status(db, inc, control, "resolved", "Demo resolution", resolution)
                inc.resolved_at = created + timedelta(minutes=35 + 20 * days_ago)
                db.commit()
            if final == "closed":
                svc.change_status(db, inc, control, "closed", "Reviewed and closed")
                inc.resolved_at = created + timedelta(minutes=50)
                db.commit()
        from .services.procedures import seed_defaults
        seed_defaults(db)
        db.execute(update(Notification).values(read_at=now))
        db.commit()
        print("Seeded TransitGuard AI demo data.")
        for email, pw in DEMO_PASSWORDS.items():
            print(f"  {email:34} {pw}")
    finally:
        db.close()


if __name__ == "__main__":
    seed(reset="--reset" in sys.argv)
