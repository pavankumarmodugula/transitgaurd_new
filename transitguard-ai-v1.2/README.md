# TransitGuard AI — pilot

TransitGuard AI is a safety, emergency and incident reporting app for bus and train drivers. It also gives control-room staff and administrators the tools to manage those reports.

The whole application is written in **Python**: **FastAPI** serves both a REST/WebSocket API and a **multi-page, server-rendered web app** built with Jinja2 templates. Data lives in **PostgreSQL** through SQLAlchemy and Alembic. The app installs on phones and tablets as a Progressive Web App. There is no React or Node build step. The browser runs small JavaScript files only for things that have to happen on the device: microphone, GPS, the live map, live alerts and offline queueing.

> **Safety principle.** AI output is advisory and labelled "AI-generated — not verified". Recommendations come only from an approved escalation matrix and never from free-form model text. The app never authorises a vehicle to continue, and it never replaces 999 or the operator's emergency procedures.

---

## Quick start

### Option A — Docker (recommended)

```bash
cp .env.example .env          # then set SECRET_KEY (and optionally GEMINI_API_KEY / OPENAI_API_KEY)
docker compose up --build
```

Open **http://localhost:8000**. The container applies the database migrations, loads the demo data once and starts the server.

### Option B — run locally with Python 3.12+

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # point DATABASE_URL at your PostgreSQL
alembic upgrade head                                    # create the schema
python -m app.seed                                      # demo accounts, routes, vehicles, sample incidents
uvicorn app.main:app --reload --port 8000
```

### Demo accounts

| Role | Email | Password |
|---|---|---|
| Bus driver | `bus.driver@transitguard.demo` | `Demo!Bus2026` |
| Bus driver 2 (nearby colleague) | `bus.driver2@transitguard.demo` | `Demo!Bus2026b` |
| Train driver | `train.driver@transitguard.demo` | `Demo!Train2026` |
| Control room | `control@transitguard.demo` | `Demo!Control2026` |
| Administrator | `admin@transitguard.demo` | `Demo!Admin2026` |

Both drivers start with an active shift: bus 4201 on route 42, and unit 185101 on Manchester–Leeds. The sample incidents are flagged **SIMULATION** so they can never be mistaken for real events. **Change or remove these accounts before any real use** (set `SEED_DEMO_DATA=false`).

---

## Screens (16)

| # | Screen | URL |
|---|---|---|
| 1 | Login & authentication | `/login` |
| 2 | Driver registration (admin approval required) | `/register` |
| 3 | Driver home dashboard | `/driver` |
| 3a | **Driver AI assistant (chat with AI, voice questions)** | `/driver/assistant` |
| 4 | Emergency SOS + confirmation/procedure screen | `/driver/sos`, `/driver/sos/{id}` |
| 5 | Incident reporting form (text + photos/audio) | `/driver/report` |
| 6 | Voice reporting (speech-to-text, AI preview, confirm, read-back) | `/driver/voice` |
| 7 | Weather monitoring (forecast vs verified) | `/driver/weather` |
| 8 | Vehicle & infrastructure fault reporting | `/driver/report/vehicle` |
| 9 | Passenger safety reporting | `/driver/report/passenger` |
| 10 | Incident & shift history (+ incident tracking) | `/driver/incidents`, `/driver/incidents/{id}` |
| 11 | Notifications (all roles) | `/notifications` |
| 12 | Control-room live dashboard (filters, simulation) | `/control` |
| 13 | Interactive incident map (Leaflet + OpenStreetMap) | `/control/map` |
| 14 | Incident management (assign, status, instruct, override) | `/control/incidents/{id}` |
| 15 | Administrator dashboard + users, vehicles, routes, categories, settings, audit | `/admin/...` |
| 16 | Analytics & operational reports (CSV export) | `/control/analytics`, `/admin/reports` |

Also included: a shift start/end screen (`/driver/shift`), an account and privacy page with location consent and a data export (`/account`), a privacy notice, an offline fallback page, and interactive API docs at **`/docs`**.

---

## How the AI works

Code: `app/services/llm.py`, `app/services/ai.py` and `app/catalog.py`.

**Models.** One setting chooses the provider. With `AI_PROVIDER=auto`, the app uses the first one that has a key:

| Order | Provider | Default model | List price per million tokens (input / output) |
|---|---|---|---|
| 1 | Anthropic | **Claude Haiku 5.5** (`claude-haiku-5-5`), the model recommended in the cost plan | $0.10 / $0.50 for prompts up to 100k tokens |
| 2 | OpenAI | **GPT-6 Luna** (`gpt-6-luna`), called through the Responses API | $0.10 / $0.50 |
| 3 | Google | **Gemini 3.5 Flash-Lite** (`gemini-3.5-flash-lite`) | set `PRICE_GEMINI_*` |
| — | none | rule-based classifier and approved-procedure answers | free |

Every AI call is logged in `ai_usage` with its token counts and cost. The figures appear in **Admin → AI usage**, next to each assistant answer, and in a monthly projection based on number of drivers and questions per day. Prompts are capped well below Haiku 5.5's 100k-token price step.

**Incident classification:**

1. **Rule-based analysis always runs first.** It works offline and returns the category, extracted details and a summary.
2. **The LLM, when configured, refines the result.** Its answer is checked against the known categories, and any summary with unsafe wording is discarded.
3. **A safety floor sets a minimum severity.** Life-safety keywords force at least that severity, and the model can only raise it.
4. **Recommendations come from the approved escalation matrix,** never from model text.
5. **If the AI call fails, the rules result is used.** **SOS never calls a model at all.**
6. **Operators can override, with a reason.** The reason is audited.

**Speech-to-text:** the browser's speech recognition first, otherwise OpenAI `gpt-transcribe` or Gemini. Claude does not accept audio.

## Driver AI assistant (`/driver/assistant`)

Code: `app/services/assistant.py` and `app/api/assistant.py`.

Drivers can type a question, or ask by voice, and get an answer in a chat. They can tap suggested questions or have answers read aloud.

- **What it knows:** every question is sent to the AI with the driver's live context: current shift, vehicle, route and stops, active weather warnings, their recent reports and their status, and the emergency contacts. Answers are therefore specific, e.g. "Which bus am I on?" or "What's happening with my report?".
- **Which model:** the configured model (Claude Haiku 5.5 by default) with the last 12 messages for context.
- **Grounded in approved procedures:** a keyword search over the **approved procedures** finds the 2–3 best matches. Only those are sent to the model, which must answer from them and name the procedure it used. If the model fails, the driver sees the plain procedure text. Administrators edit procedures in **Admin → Procedures**. The 15 seeded procedures are pilot samples and must be replaced with your operator's wording.
- **Safety:**
  - A strict system prompt forbids authorising movement, bypassing safety systems or ignoring rules.
  - Every reply is checked, and unsafe wording is replaced with a safe answer.
  - A message that describes an emergency gets "call 999 / SOS" first, with Call 999 and SOS buttons.
  - The chat only works after the driver confirms the vehicle is stopped, and switches off if the phone detects movement.
- **Incident detection:** if a question describes an incident, the reply offers a **"Report: …" button** that opens the report form already filled in.
- **Offline mode:** with no API key, or if the provider fails, a built-in assistant answers questions about the shift, weather, reports, contacts, app help, passenger illness, wellbeing and known incident types from the app's own data. It says clearly when a question needs the full AI.
- **Admin and privacy:** the conversation history is saved per driver, can be cleared by the driver and is included in their data export. An administrator can switch the assistant off in **Admin → Settings**.

API: `POST /api/assistant/ask` `{"message": "..."}` · `GET /api/assistant/history` · `DELETE /api/assistant/history` · `GET /api/assistant/status`

## Storage: local folder or AWS S3

Code: `app/services/objectstore.py`, `app/services/records.py` and `app/tools/s3_setup.py`.

| What | Key in storage | Notes |
|---|---|---|
| Photos / recordings | `attachments/YYYY/MM/*.bin` | Encrypted by the app (Fernet) **and** by S3 (SSE-S3) |
| One record per incident | `incidents/YYYY/<ref>.json` | SOS records include who was alerted, by which channel, and who replied |
| Raw GPS | `gps/YYYY/MM/DD/HH/*.jsonl` | Moved out of the database every 10 minutes and **deleted after 90 days** |
| Audit log | `logs/audit/YYYY/MM/DD.jsonl` | Archived daily |

**Switching to S3:**

1. Create an AWS account. Turn on MFA for the root account and set a budget alert.
2. In `.env`, set `STORAGE_BACKEND=s3`, `S3_BUCKET=your-bucket-name` and `S3_REGION=eu-west-2`, plus AWS keys (or use an IAM role).
3. Run `python -m app.tools.s3_setup` once, using admin credentials. It creates the bucket and applies these settings:
   - block all public access
   - AES-256 encryption at rest
   - versioning
   - an **HTTPS-only** bucket policy
   - a **90-day expiry on `gps/`**

   It then runs a read/write test. `python -m app.tools.s3_setup --check` re-checks the bucket later.
4. Run the app with a least-privilege IAM user or role. A ready-made policy is in `deploy/aws-iam-policy.json`.
5. **Admin → dashboard → "Test storage & archive now"** confirms everything works.

**Cloudflare R2 / Backblaze B2** use the same code. Set `S3_ENDPOINT_URL` and that provider's keys; any setting the provider doesn't support is reported by the setup tool.

## SOS alerts

Code: `app/services/sos.py` and `app/services/alerts.py`. This path is plain code and never waits on AI.

1. **The driver holds SOS for two seconds**, which prevents accidental presses. If there's no signal, the SOS is queued on the phone, sent automatically when signal returns, and the screen offers to call control directly.
2. **Control is alerted at once:** a full-screen live alert with sound, plus SNS push and SMS.
3. **The nearest on-shift colleagues are alerted next** (within 5 km by default), with a live alert, one short spoken line ("respond only when stopped") and SNS push. Distance comes from live location, which drivers on shift share every 30 seconds with consent. Location is deleted when the shift ends.
4. **If no colleague replies within 60 seconds, the search widens** (20 km, then everyone on shift) and **SMS** goes out. A colleague tapping **"I'm on my way"** stops the widening, and control stays on the incident.
5. **"I'm safe"** cancels the SOS. The cancellation is logged, and control and alerted colleagues are told.
6. **Every step is written to the incident record in storage.** Control sees the full alert log on the incident page.

**Turning on real push and SMS:** set `SNS_ENABLED=true`. Real **SMS** needs only a mobile number on each user's profile. For **mobile push**, each user needs an SNS endpoint ARN from a native or wrapped app (FCM/APNs); until then the in-app live alert is the push channel. **AWS SMS sandbox:** a new account can text only verified numbers and has a low spend cap. Ask AWS to raise it before go-live, and don't buy a UK short code. **Training and simulation SOS alerts never send real messages.**

The demo includes a second bus driver, **Amira Khan**, about 2 km from Dan, so the "nearest colleague" alert can be demonstrated. Use **Control → Simulation → "Driver SOS"** or press SOS as Dan. Amira's sign-in is `bus.driver2@transitguard.demo` / `Demo!Bus2026b`.

## Offline page, caching and sign-in after a restart

- When the server is stopped or the phone has no signal, the browser shows the **offline page**. It now checks every 5 seconds and **reloads automatically** when the server is back, and has a "Try again now" button.
- Pages are never cached (`Cache-Control: no-store`), and app files are always fetched fresh when online. Updates therefore show up straight away, and you won't see an old signed-in or signed-out page.
- **Sessions survive a server restart on purpose,** so a driver mid-shift isn't logged out. They end on **Sign out**, after `ACCESS_TOKEN_MINUTES` (10 hours), or when an admin deactivates the user. To sign everyone out on every restart, set `SESSIONS_RESET_ON_STARTUP=true`.
- To reset a browser completely, open DevTools (F12) → Application → **Clear site data**.

## Weather

Code: `app/services/weather.py`.

The app uses **Open-Meteo**, which is free and needs no key. A background task checks three points along every active route every 15 minutes, using the next 12 hours of forecast. It applies transport thresholds for heavy rain, flood risk (accumulated rainfall), strong gusts, snow and ice, fog, and extreme heat or cold. New warnings are stored once per route, type and 6-hour window. They are sent to drivers currently on that route and to the control room. Every message is labelled **FORECAST** and shown separately from **verified** hazards reported by drivers. If the weather API can't be reached, the app says so and does not invent data.

## Real-time & notifications

- WebSocket at `/ws`. The control room gets new incidents and updates live, the dashboard refreshes itself, and critical or SOS alerts show a full-screen alert with a sound. Drivers get instructions live, with read-back.
- In-app notifications are stored for every user.
- Email via SMTP is optional, configured in `.env` and switched on in **Admin → Settings**. It is never sent for simulations.

## Simulation mode

From the control-room dashboard you can run four scenarios: **bus breakdown**, **train passenger emergency**, **track obstruction** and **severe weather**. Everything created this way is flagged `is_simulation`, badged and prefixed `[SIMULATION]`, is never emailed, and can be cleared with one click. Drivers can also mark SOS alerts or reports as training.

## Security & UK GDPR

- bcrypt password hashing and JWT sessions, which are tracked server-side so logout, password resets and deactivation revoke them.
- Role-based access (driver / control / admin). Drivers can only see their own incidents and attachments.
- HttpOnly cookies, CSRF protection (double-submit token) on every form and on cookie-authenticated API calls, and an origin check on WebSockets.
- Security headers: CSP, HSTS in production, X-Frame-Options and others.
- Rate limiting on login, registration, reports, SOS and transcription.
- Uploads are checked for type, size and file signature, and stored **encrypted at rest** (Fernet). They can only be fetched through access-checked endpoints.
- Audit log covering sign-ins, reports, status changes, overrides, attachment views, exports and admin changes.
- Location is stored **only with explicit consent**, and only on reports the driver submits; there is no background tracking. The app also provides a privacy notice, a self-service data export and configurable retention periods.
- **Encrypted communication:** run behind HTTPS/TLS in production (a reverse proxy such as Caddy, nginx or a cloud load balancer). Set `ENVIRONMENT=production` for secure cookies and HSTS.

**Fallback reporting:** if the network drops, text reports are queued on the device and sent automatically when the connection returns. The offline page always shows 999 and radio guidance. If the AI fails, the rule-based classifier takes over.

---

## Project structure

```
app/
  main.py              FastAPI app, middleware, error handling, background weather task
  config.py            settings from environment
  models.py            SQLAlchemy models (14 spec tables + sessions + settings)
  security.py          hashing, JWT sessions, RBAC, CSRF, rate limiting
  catalog.py           incident categories + classifier & safety-floor rules
  ws.py                WebSocket connection manager
  seed.py              demo data
  services/            ai, weather, incidents, notify, storage, analytics, simulation, audit, settings
  api/                 JSON REST API (auth, driver, incidents, weather/notifications/analytics, admin)
  web/                 server-rendered pages (auth, driver, control, admin)
  templates/           Jinja2 templates
  static/              CSS, JS (live alerts, voice, map, offline), PWA manifest + service worker, Leaflet
alembic/               database migrations
tests/                 pytest suite (AI, weather, end-to-end workflows, security)
scripts/               start.sh (container), run_tests.sh, smoke_test.py
```

## Testing

```bash
sh scripts/run_tests.sh                        # 63 automated tests on a throwaway SQLite DB
python scripts/smoke_test.py http://localhost:8000   # opens every screen as every role on a running server
```

The tests cover all four scenarios in the specification, the SOS flow (alerting the nearest colleague, widening with SMS, replies, "I'm safe"), S3 storage and SNS via `moto` (no real AWS needed), Claude, OpenAI and Gemini response handling and cost calculation, grounding in approved procedures, SOS, image upload, encryption and access, AI fallback and the safety floor, human override, role checks, CSRF, rate limiting, location consent, registration approval, admin CRUD, simulation isolation and weather threshold logic.

## Key API endpoints

See `/docs` for the full list.

`POST /api/auth/login` · `POST /api/incidents` (multipart) · `POST /api/incidents/analyze` · `POST /api/incidents/sos` · `GET /api/incidents` (filters) · `PATCH /api/incidents/{id}/status` · `POST /api/incidents/{id}/assign|override|message` · `POST /api/voice/transcribe` · `GET /api/weather/route/{id}` · `GET /api/weather/alerts` · `POST /api/notifications/broadcast` · `GET /api/analytics/summary` · `POST /api/simulation/run` · `/api/admin/*` · `WS /ws`

## Known limitations of the pilot

- The incident classifier's keyword rules are in English and tuned to UK operations. Review `app/catalog.py` with your safety team before use.
- Rate limiting is held in memory, per process. If you run several instances, use a shared store such as Redis.
- Emergency contacts and teams are demo values. Replace them in **Admin → Settings**.
- This is a pilot. It has not been assured under operator safety-management processes and must not be used as a primary safety-critical system.
