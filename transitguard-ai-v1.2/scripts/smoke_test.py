"""Live smoke test against a running server: logs in as every demo role and opens every screen.

Usage:  python scripts/smoke_test.py [http://localhost:8000]
"""
import re
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
ACCOUNTS = {
    "driver": ("bus.driver@transitguard.demo", "Demo!Bus2026",
               ["/driver", "/driver/shift", "/driver/sos", "/driver/report", "/driver/report/vehicle", "/driver/report/passenger",
                "/driver/voice", "/driver/weather", "/driver/incidents", "/notifications", "/account"]),
    "control": ("control@transitguard.demo", "Demo!Control2026",
                ["/control", "/control/map", "/control/broadcast", "/control/analytics", "/notifications"]),
    "admin": ("admin@transitguard.demo", "Demo!Admin2026",
              ["/admin", "/admin/users", "/admin/vehicles", "/admin/routes", "/admin/categories", "/admin/settings",
               "/admin/audit", "/admin/reports"]),
}
failures = 0
for role, (email, pw, pages) in ACCOUNTS.items():
    c = httpx.Client(base_url=BASE, timeout=30)
    token = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/login").text).group(1)
    r = c.post("/login", data={"email": email, "password": pw, "csrf_token": token})
    for p in pages:
        r = c.get(p)
        ok = r.status_code == 200
        failures += not ok
        print(f"{'OK ' if ok else 'ERR'} {r.status_code} {role:8} {p}")
print("health:", httpx.get(BASE + "/api/health").json())
sys.exit(1 if failures else 0)
