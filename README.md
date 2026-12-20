# SENTINEL — Clinical Escalation Agent

> **Hackanova 5.0 · The Three Hackeeters**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white) ![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white) ![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black) ![TypeScript](https://img.shields.io/badge/TypeScript-5.9-3178C6?logo=typescript&logoColor=white) ![License](https://img.shields.io/badge/License-All%20rights%20reserved-lightgrey)

SENTINEL is a real-time clinical escalation prototype. It ingests patient vital signs (from a CSV replay, REST or WebSocket), validates them, scores them with a five-sublayer risk engine, asks a large language model to reason about high-risk cases, and then acts on its own: SMS, voice call, email, push notification, EMS dispatch, appointment link, or a fall protocol. Escalations are written to a PostgreSQL audit log and shown in a React dashboard.

> **Medical disclaimer.** This is a hackathon prototype. It runs on synthetic data, has not been clinically validated, and has only prototype-grade security. Do not use it to make decisions about real patients.

## Demo / Screenshots

Screenshots and a demo video are coming soon.

---

## Table of Contents

1. [Demo / Screenshots](#demo--screenshots)
2. [Architecture](#architecture)
3. [Features](#features)
4. [Tech Stack](#tech-stack)
5. [Repository Structure](#repository-structure)
6. [Getting Started](#getting-started)
7. [Environment Variables](#environment-variables)
8. [Processing Pipeline](#processing-pipeline)
9. [Signal Processor](#signal-processor)
10. [Scoring Engine](#scoring-engine)
11. [ML Model — Isolation Forest](#ml-model--isolation-forest)
12. [LLM Reasoning Engine](#llm-reasoning-engine)
13. [Escalation Engine](#escalation-engine)
14. [API Reference](#api-reference)
15. [Data Models](#data-models)
16. [Database](#database)
17. [Redis Keys and Channels](#redis-keys-and-channels)
18. [Frontend](#frontend-1)
19. [Nearby Doctors](#nearby-doctors-1)
20. [Dataset and Simulator](#dataset-and-simulator)
21. [Per-Customer Configuration](#per-customer-configuration)
22. [Ingestion Adapters](#ingestion-adapters)
23. [Authentication and Roles](#authentication-and-roles)
24. [Clinician Feedback Loop](#clinician-feedback-loop)
25. [Observability and Metrics](#observability-and-metrics)
26. [Audit Export and Compliance](#audit-export-and-compliance)
27. [Testing](#testing)
28. [Security Notes](#security-notes)
29. [Production Hardening (Changelog)](#production-hardening-changelog)
30. [Known Limitations and Bugs](#known-limitations-and-bugs)
31. [Troubleshooting](#troubleshooting)
32. [My Contributions](#my-contributions)
33. [Limitations & Disclaimer](#limitations--disclaimer)
34. [Team](#team)
35. [License](#license)

---

## Architecture

```
 data/dataset.csv          REST client              WebSocket client
        │                       │                          │
        ▼                       ▼                          ▼
  DataSimulator        POST /vitals/ingest        WS /ws/vitals/{pid}
        └───────────────────────┼──────────────────────────┘
                                ▼
                         VitalsPipeline
                                │
                 ┌──────────────▼───────────────┐
                 │ 1. SignalProcessor           │  plausibility, interpolation,
                 │                              │  flags, trends, hard overrides
                 └──────────────┬───────────────┘
                 ┌──────────────▼───────────────┐
                 │ 2. ScoringEngine             │  SL1 thresholds, SL2 context,
                 │    (+ Isolation Forest, MEWS)│  SL3 syndromes, SL4 trends,
                 └──────────────┬───────────────┘  SL5 anomaly → score 0–100
                                │ HIGH / CRITICAL only
                 ┌──────────────▼───────────────┐
                 │ 3. LLMClient                 │  Claude → Gemini → rules
                 └──────────────┬───────────────┘
                                │ HIGH / CRITICAL / fall event
                 ┌──────────────▼───────────────┐
                 │ 4. EscalationEngine          │  SMS, call, email, FCM, EMS,
                 │    (+ FallProtocol)          │  Calendly, audit log
                 └──────────────┬───────────────┘
                                ▼
          Redis (live state)  ·  PostgreSQL (audit_log)
                                ▲
                                │ HTTP polling (Vite proxy)
                        React dashboard (:3000)
```

All four stages are awaited one after another for each reading; the fall protocol and slow EMS retries continue in the background.

Where per-customer adaptation plugs in, without changing the four stages:

| Point | What plugs in |
|---|---|
| Before stage 1 | [Ingestion adapters](#ingestion-adapters) turn any source format into a `VitalReading` |
| Stage 2 | [Configuration](#per-customer-configuration): SL1 thresholds, SL3 criteria, band cutoffs |
| Stage 4 | Configuration: which channels are enabled; plus the alert cooldown |

---

## Features

- **Pluggable ingestion**: CSV replay (auto-started with the server), REST, WebSocket, and an example third-party telemetry format.
- **Per-hospital, per-ward and per-patient configuration** of thresholds, band cutoffs and escalation channels.
- **Authentication and role-based access** (Admin, Doctor, Nurse, Technician).
- **Alert cooldown**, with suppressed repeats recorded in the audit trail.
- **Signal validation**: plausibility ranges, last-valid-value interpolation, signal-quality gating, sliding-window trends, HRV baseline tracking.
- **Seven hard overrides** that force a CRITICAL score of 100.
- **Five-sublayer scoring** with a MEWS cross-check, a plain-language explanation, and a HOLD log for borderline patients.
- **Isolation Forest** anomaly detection on seven vitals.
- **Three-tier reasoning**: Claude with extended thinking, then Gemini, then a deterministic rule engine, so a result is produced without any API key.
- **Autonomous escalation**: parallel dispatch for CRITICAL, appointment and alerts for HIGH, a timed fall protocol with acknowledgement.
- **Audit log** in PostgreSQL for every escalation.
- **Nearby medical facilities** ranked from OpenStreetMap, optionally enriched with Google ratings through SerpAPI.
- **Dashboard** with live vitals, risk score, explanation drawer, audit trail, system health, contacts, appointment booking and nearby doctors.

---

## Tech Stack

### Backend

| Area | Technology |
|---|---|
| Language | Python (developed with 3.12) |
| API | FastAPI, Uvicorn, Pydantic v2 |
| Live state | Redis (`redis.asyncio`) |
| Database | PostgreSQL, SQLAlchemy 2.0 async, asyncpg |
| ML | scikit-learn Isolation Forest, NumPy, pandas, joblib |
| HTTP | httpx |
| LLMs | Anthropic Claude and Google Gemini (called over REST) |
| Alerts | Twilio (SMS + voice), Resend (email), Firebase Cloud Messaging |
| Other services | Calendly, SerpAPI, OpenStreetMap Overpass, optional EMS endpoint |
| Auth | PyJWT (HS256), scrypt password hashing |
| Testing | pytest, pytest-asyncio, fakeredis, SQLite (aiosqlite) |

### Frontend

| Area | Technology |
|---|---|
| UI | React 19.1, TypeScript 5.9 |
| Build | Vite 7 |
| Styling | Tailwind CSS 4 (via `@tailwindcss/postcss`) |
| Graphics | Hand-written SVG and `<canvas>` |
| Package manager | pnpm workspaces (developed with Node 24, pnpm 10) |

The sandbox also ships a full shadcn/ui component set with Radix, Recharts and Framer Motion as dependencies. The SENTINEL pages do not import any of them.

---

## Repository Structure

```
SENTINEL/
├── README.md
├── .env.example                     Environment template (copy to .env)
├── COMPLIANCE.md                    What is simulated, what is stored, what must change (a gap list)
├── backend/
│   ├── app/
│   │   ├── main.py                  FastAPI app, startup wiring, /health, auto-simulation
│   │   ├── api/auth.py              Authentication / permission dependencies
│   │   ├── api/routes/
│   │   │   ├── auth.py              Login and user management
│   │   │   ├── config.py            Configuration CRUD and ward assignment
│   │   │   ├── vitals.py            Ingest, latest reading, fall acknowledge, WebSocket
│   │   │   ├── simulator.py         Start / stop / status
│   │   │   ├── audit.py             Audit queries, clinician feedback and stats, Admin export
│   │   │   ├── system.py            /metrics (Prometheus) and the System Health summary
│   │   │   ├── settings.py          Contacts, test SMS/email, Calendly
│   │   │   └── doctors.py           Nearby facilities (OSM + SerpAPI)
│   │   ├── core/                    Constants, Redis client, rule engine, security, metrics
│   │   ├── ingestion/               Source adapters (canonical, CSV, flat telemetry)
│   │   ├── models/                  Pydantic models, including clinical_config.py
│   │   ├── services/
│   │   │   ├── pipeline.py          Orchestrates the four stages
│   │   │   ├── signal_processor.py
│   │   │   ├── scoring_engine.py
│   │   │   ├── llm_client.py        Claude tier + fallback chain
│   │   │   ├── llm_prompts.py
│   │   │   ├── gemini_client.py
│   │   │   ├── rule_fallback.py
│   │   │   ├── escalation_engine.py
│   │   │   ├── fall_protocol.py
│   │   │   ├── notification_service.py
│   │   │   ├── ems_service.py
│   │   │   ├── appointment_service.py
│   │   │   ├── contacts.py          Merged env + Redis alert recipients
│   │   │   ├── cooldown.py          Alert de-duplication
│   │   │   ├── feedback_stats.py    False-positive rates from clinician feedback
│   │   │   ├── channels.py          Per-patient channel switches
│   │   │   ├── config_service.py    Resolves a patient's configuration
│   │   │   └── simulator.py         CSV replay
│   │   ├── db/                      SQLAlchemy engine, models, audit/user/config repositories
│   │   └── ml/                      Isolation Forest wrapper and training script
│   ├── tests/                       Unit tests
│   │   └── e2e/                     End-to-end tests against a running server
│   ├── requirements.txt
│   ├── docker-compose.yml           Redis + PostgreSQL
│   ├── pytest.ini · conftest.py
│   └── setup.bat · run_server.bat · run_tests.bat
├── data/
│   ├── dataset.csv                  1,000 synthetic readings
│   ├── generate_dataset.py
│   └── .keep · test.txt             Empty placeholders
├── doctors/                         Standalone OpenStreetMap experiment
│   ├── fetch_doctors.py · server.py · read_real.py · test_read.py
│   └── README.md
└── frontend/Asset-Manager/          pnpm workspace (Replit scaffold)
    ├── package.json · pnpm-workspace.yaml · pnpm-lock.yaml
    ├── tsconfig.json · tsconfig.base.json · .npmrc
    ├── .replit · .replitignore · replit.md · .gitignore
    ├── artifacts/
    │   ├── mockup-sandbox/          ★ The SENTINEL dashboard
    │   │   ├── vite.config.ts       Port, base path, backend proxy
    │   │   ├── mockupPreviewPlugin.ts   Auto-generates the page route map
    │   │   ├── index.html · components.json · postcss.config.js
    │   │   └── src/
    │   │       ├── App.tsx · main.tsx · index.css
    │   │       ├── .generated/mockup-components.ts
    │   │       ├── lib/sentinelApi.ts    Typed backend client
    │   │       ├── lib/utils.ts
    │   │       ├── hooks/                use-mobile, use-toast
    │   │       ├── components/ui/        55 shadcn/ui components
    │   │       └── components/mockups/sentinel/
    │   │           ├── _SentinelNav.tsx  Sidebar layout
    │   │           ├── Login.tsx · Dashboard.tsx · AuditTrail.tsx
    │   │           └── SystemHealth.tsx · NearbyDoctors.tsx · Settings.tsx
    │   └── api-server/              Express 5 template (not used by SENTINEL)
    ├── lib/                         api-spec, api-zod, api-client-react, db (template)
    ├── scripts/                     hello.ts, post-merge.sh
    └── attached_assets/             A pasted design prompt kept for reference
```

---

## Getting Started

### Prerequisites

- Python 3.11 or newer (3.12 used in development)
- Node.js 24 and pnpm
- Docker (or your own Redis 7 and PostgreSQL 15)
- Optional: API keys for the services you want to use

### Quick start (demo without external API keys)

With Docker, Python and the included dataset, the backend runs without any third-party API keys: LLM reasoning falls back to the rule engine, EMS dispatch is mocked, and SMS, email and push are skipped. All secrets come from your environment; nothing is hardcoded. From the repository root (Git Bash, macOS or Linux; PowerShell users: `$env:NAME = "value"`):

```bash
python -m venv venv && source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt
(cd backend && python app/ml/train_isolation_forest.py)   # the model file is not committed

export POSTGRES_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@localhost:5432/netrika"
export REDIS_URL="redis://localhost:6379/0"
export JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export SENTINEL_ADMIN_EMAIL="admin@your-hospital.test"
export SENTINEL_ADMIN_PASSWORD="<12+ characters>"
export INGEST_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"

(cd backend && docker compose up -d)                   # Redis + PostgreSQL, password from POSTGRES_PASSWORD
cd backend && uvicorn app.main:app --reload --port 8000
```

Sign in with `SENTINEL_ADMIN_EMAIL` / `SENTINEL_ADMIN_PASSWORD`, then start the frontend as described below. Full details, including every optional service, are in the steps that follow.

### 1. Clone

```bash
git clone https://github.com/ParthChauhan1658/SENTINEL-AI.git
cd SENTINEL-AI
```

### 2. Start Redis and PostgreSQL

```bash
cd backend
export POSTGRES_PASSWORD="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"   # any value; reuse it in DATABASE_URL
docker compose up -d
```

`docker-compose.yml` reads `POSTGRES_USER` (default `postgres`), `POSTGRES_PASSWORD` (placeholder default `change_me_local_dev_only`), `POSTGRES_DB` (default `netrika`), `POSTGRES_PORT`, `REDIS_PORT`, and the container names `SENTINEL_PG_CONTAINER` / `SENTINEL_REDIS_CONTAINER` from your environment or a `.env` file beside it. Ports bind to `127.0.0.1` only. If you change `POSTGRES_PASSWORD` after the volume exists, PostgreSQL keeps the old one; remove the volume to reset it.

| Service | Image | Port | Notes |
|---|---|---|---|
| Redis | `redis:7-alpine` | 6379 | container `sentinel_redis` |
| PostgreSQL | `postgres:15-alpine` | 5432 | container `sentinel_postgres`, user `postgres`, database `netrika`, password from `POSTGRES_PASSWORD`, volume `sentinel_pg_data` |

The compose credentials differ from the code's built-in default URL (`sentinel:sentinel@localhost:5432/sentinel`), so set `DATABASE_URL` to match:

```
DATABASE_URL=postgresql+asyncpg://postgres:<your POSTGRES_PASSWORD>@localhost:5432/netrika
```

Redis and PostgreSQL are both needed. The server starts without PostgreSQL, but nobody can sign in, no audit entries are saved and configuration falls back to the built-in defaults.

### 3. Backend

From the repository root:

```bash
python -m venv venv
venv\Scripts\activate            # Windows
source venv/bin/activate         # macOS / Linux

pip install -r backend/requirements.txt
cp .env.example .env             # then edit .env (it lives at the repository root)
```

Set at least these before the first start, so you can sign in:

```
JWT_SECRET=<32+ random characters>
SENTINEL_ADMIN_EMAIL=admin@your-hospital.test
SENTINEL_ADMIN_PASSWORD=<12+ characters>
```

**Delete or comment out every line in `.env` that you leave blank**, especially `REDIS_URL`, `DATABASE_URL` and `RESEND_FROM_EMAIL`. An empty value replaces the built-in default with an empty string.

Train the anomaly model (the `.pkl` file is not committed):

```bash
cd backend
python app/ml/train_isolation_forest.py
```

Run the server:

```bash
uvicorn app.main:app --reload --port 8000
```

- Health check: http://localhost:8000/health
- Interactive API docs: http://localhost:8000/docs

On startup the server begins replaying `data/dataset.csv` as patient `P01`, in a loop.

> ⚠️ With real Twilio, Resend or EMS settings, this replay triggers **real messages and calls**, repeatedly, limited only by the alert cooldown (5 minutes by default). Leave those variables unset unless you are testing delivery on purpose.

#### Windows batch files

| Script | Purpose |
|---|---|
| `backend\setup.bat` | Creates a virtual environment and installs dependencies |
| `backend\run_server.bat [port]` | Installs requirements and runs Uvicorn with reload |
| `backend\run_tests.bat [-v \| --slow]` | Runs the test suite |

Some comments in these files mention an older `D:\Hackanova` path, and `run_server.bat` looks for `.env` inside `backend/` although the app loads it from the repository root.

### 4. Frontend

```bash
cd frontend/Asset-Manager
pnpm install
cd artifacts/mockup-sandbox
pnpm dev
```

Open **http://localhost:3000/preview/sentinel/Login** and sign in with the Admin account from `.env`. The bare root URL only shows a "Component Preview Server" placeholder.

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `3000` | Dev server port |
| `BASE_PATH` | `/` | URL base (Replit uses `/__mockup` on port 8081) |

Scripts in `mockup-sandbox`: `dev`, `build`, `preview`, `typecheck`.

**Platform note.** `pnpm-workspace.yaml` excludes most native binaries (the project began on Replit, which is Linux x64). Windows works because `mockup-sandbox/package.json` lists the Windows x64 binaries (`rollup`, `@tailwindcss/oxide`, `lightningcss`) as direct dev dependencies. For macOS or ARM, remove the matching exclusions under `overrides`.

**Supply-chain setting.** `minimumReleaseAge: 1440` makes pnpm refuse packages published less than a day ago. Keep it.

---

## Environment Variables

Loaded from `.env` at the repository root. Variables already set in the shell take priority.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `REDIS_URL` | No | `redis://localhost:6379/0` | Redis connection |
| `DATABASE_URL` | Recommended | `postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel` | Must use `postgresql+asyncpg://` |
| `IF_MODEL_PATH` | No | `backend/app/ml/sentinel_if.pkl` | Trained model file |
| `ANTHROPIC_API_KEY` | No | — | Claude reasoning (tier 1) |
| `GEMINI_API_KEY` | No | — | Gemini reasoning (tier 2) |
| `TWILIO_ACCOUNT_SID` | No | — | SMS and voice |
| `TWILIO_AUTH_TOKEN` | No | — | SMS and voice |
| `TWILIO_FROM_NUMBER` | No | — | Sender number |
| `EMERGENCY_CONTACT_NUMBERS` | For SMS/calls | — | Comma-separated; prefix `#` to disable one |
| `EMERGENCY_CONTACT_EMAILS` | For email | — | Comma-separated; prefix `#` to disable one |
| `RESEND_API_KEY` | No | — | Email through Resend |
| `RESEND_FROM_EMAIL` | No | `SENTINEL <onboarding@resend.dev>` | Sender address |
| `FIREBASE_CREDENTIALS_JSON` | No | — | Service-account JSON on one line (push notifications) |
| `EMS_API_URL` | No | empty = mock | EMS dispatch endpoint |
| `CSV_DATA_DIR` | No | `<repo>/data` | Folder containing `dataset.csv` |
| `SIMULATE_INTERVAL` | No | `0.5` | Seconds between replayed rows |
| `CALENDLY_API_TOKEN` | No | — | Appointment links |
| `CALENDLY_EVENT_TYPE_URI` | For automatic booking | — | Event type used on HIGH escalations. **Missing from `.env.example`**; add it yourself |
| `SERP_API_KEY` | No | — | Google ratings for nearby facilities |
| `JWT_SECRET` | Recommended | random per start | Token signing key, 32+ characters (shorter values stop startup) |
| `JWT_EXPIRE_MINUTES` | No | `480` | Login lifetime |
| `SENTINEL_ADMIN_EMAIL`, `SENTINEL_ADMIN_PASSWORD` | First start | — | Creates the first Admin while no users exist (password 12+ characters) |
| `INGEST_API_KEY` | No | disabled | Shared key devices send as `X-Ingest-Key` |
| `CORS_ALLOWED_ORIGINS` | No | `http://localhost:3000,http://127.0.0.1:3000` | Browser origin allow-list; `*` is ignored |
| `ALERT_COOLDOWN_SECONDS` | No | `300` | Repeat-escalation suppression window; `0` disables |
| `METRICS_TOKEN` | No | disabled | Static bearer token (16+ characters) a Prometheus scraper can use for `/metrics` |
| `METRICS_WINDOW_SECONDS` | No | `900` | Rolling window for latency quantiles and the `*_window` series |
| `AUDIT_EXPORT_MAX_ROWS` | No | `50000` | Largest audit export; bigger ranges get `413` |

---

## Processing Pipeline

For every reading, `VitalsPipeline` does the following:

1. Runs the **SignalProcessor**.
2. Caches the raw reading at `sentinel:vitals:{pid}:latest` (30 s lifetime).
3. Publishes the processed reading on `vitals:processed:{pid}`.
4. Publishes `HARD_OVERRIDE_DETECTED` if an override fired.
5. Runs the **ScoringEngine**.
6. Calls the **LLMClient** when the band is HIGH or CRITICAL.
7. Calls the **EscalationEngine** when the band is HIGH or CRITICAL, or the reading carries `POSSIBLE_FALL` or `CONFIRMED_FALL`.

Step 5 first resolves the patient's [configuration](#per-customer-configuration).

---

## Signal Processor

### Signal quality gate

If `signal_quality` is below **20**, every vital is replaced by its last valid value and marked interpolated. Nothing is added to the trend windows, and no flags or hard overrides are produced.

### Plausibility ranges (minimum inclusive, maximum exclusive)

A value outside its range is replaced by the last valid one.

| Field | Range | Field | Range |
|---|---|---|---|
| Heart rate | 20–250 | HRV | 5–200 |
| Respiratory rate | 4–60 | ECG ST deviation | −5 to 5 |
| SpO₂ | 50–100.1 | ECG QTc | 200–700 |
| Temperature | 32–43 | Stress score | 0–100.1 |
| Signal quality | 0–100.1 | Steps per hour | 0–40000 |
| Sleep efficiency, deep sleep, REM | 0–100.1 | | |

### Derived signals

- Sliding window of **12** readings per vital in Redis.
- HRV baseline as an exponential moving average (alpha 0.1).
- Trend slope by linear fit (scaled ×120), once at least 3 points exist.
- **Acute HRV drop**: HRV below 60% of baseline.
- `VIGOROUS` activity sets a heart-rate suppressor flag.
- `SEDENTARY` activity with high-warning heart rate sets an amplifier flag.
- Location is passed on only when it is not stale.

### Threshold flags

| Vital | Critical low | Warning low | Normal | Warning high | Critical high |
|---|---|---|---|---|---|
| Heart rate (bpm) | < 40 | 40 to < 51 | 51 to < 91 | 91 to < 111 | ≥ 111 |
| SpO₂ (%) | < 85 | 85 to < 92 | ≥ 92 | — | — |
| Respiratory rate (/min) | < 8 | 8 to < 12 | 12 to < 21 | 21 to < 25 | ≥ 25 |
| Temperature (°C) | < 35 | 35 to < 36 | 36 to < 38 | 38 to < 39 | ≥ 39 |
| HRV (ms) | < 15 | 15 to < 26 | ≥ 26 | — | — |

### Hard overrides (in priority order)

| Override | Condition |
|---|---|
| `ECG_LETHAL_RHYTHM` | Rhythm is VT or VF |
| `ECG_ST_ELEVATION` | ST deviation > 1.0 mm |
| `SPO2_CRITICAL` | SpO₂ < 85% |
| `HR_SEVERE_TACHY` | Last two heart rates > 150 |
| `HYPERTHERMIA_CRITICAL` | Temperature > 40 °C |
| `RESP_SPO2_COMBINED` | Respiratory rate > 30 and SpO₂ < 92 |
| `FALL_UNRESPONSIVE` | `CONFIRMED_FALL` and the last two step counts are 0 |

Any override sets the final score to **100** and the band to **CRITICAL**.

---

## Scoring Engine

The SL1 table, SL3 criteria and band cutoffs below are the **built-in defaults**; each can be overridden per hospital, ward or patient.

### SL1 — Vital thresholds

| Vital | 3 points | 2 points | 1 point | Weight |
|---|---|---|---|---|
| Heart rate | ≤ 40 or ≥ 131 | 111–130 | 41–50 or 91–110 | ×3 |
| Respiratory rate | ≤ 8 | ≥ 25 | 9–11 or 21–24 | ×4 |
| SpO₂ | ≤ 91 | 92–93 | 94–95 | ×4 |
| Temperature | ≤ 35 | ≥ 39.1 | 35.1–36 or 38.1–39 | ×2 |
| HRV | < 25 | 25–39 | 40–54 | ×3 |

The weighted sum is normalised as `raw / 48 × 40`.

### SL2 — Context adjustment

Activity and rhythm rules apply in this order of precedence:

| Context | Effect |
|---|---|
| Vigorous activity | Heart-rate points ×0.5, HRV points ×0.333 |
| AFIB or VT | Heart-rate points ×1.5 |
| Sedentary | Heart-rate points ×1.25 |

Additional adjustments: stress above 70 adds 8; acute HRV drop adds 2; deep sleep below 15% sets a floor of 8 on the final score.

### SL3 — Syndrome patterns

| Syndrome | Criteria | Points |
|---|---|---|
| SIRS (early sepsis) | HR > 90, temp > 38, RR > 20 | 25 |
| Hypoxic episode | SpO₂ < 94, HR > 95, RR > 20, steps 0 or missing | 25 |
| Distributive shock | HR > 100, HRV < 30 | 30 |
| Autonomic collapse | HRV < 25, HR > 100, stress > 80 | 20 |
| Respiratory failure | SpO₂ ≤ 91 and (RR ≥ 25 or RR ≤ 8) | 25 |
| Multi-system stress | At least 4 of 5 vitals scoring in SL1 | 20 |
| qSOFA proxy | At least 2 of: RR ≥ 22; HRV < 30; HRV < 25 with stress > 85 | 25 |

### SL4 — Deterioration trends (needs 6 or more readings)

| Trend | Criteria | Points |
|---|---|---|
| Rapid heart-rate ascent | Difference between half-window means > 10 | 10 |
| Sustained SpO₂ decline | More than 8 falling consecutive pairs | 10 |
| HRV collapse | Drop > 12 | 8 |
| Inverse HR/SpO₂ | HR rise > 5, more than 6 falling SpO₂ pairs, no motion | 12 |
| Temperature trajectory | 4 or more non-decreasing readings (a flat line also counts) | 6 |

### SL5 — Isolation Forest

| Anomaly score | Points |
|---|---|
| < 0.5 | 0 |
| 0.5 to < 0.6 | 5 |
| 0.6 to < 0.8 | 10 |
| ≥ 0.8 | 15 |

### Final score and bands

`final = min(100, SL2 (which includes reweighted SL1) + SL3 + SL4 + SL5)`, rounded to one decimal.

| Score | Band | Meaning | Action |
|---|---|---|---|
| 0–29 | NOMINAL | Routine monitoring | None |
| 30–49 | ELEVATED | Increased vigilance | HOLD log only |
| 50–69 | WARNING | Clinical review within 30 minutes | HOLD log only |
| 70–79 | HIGH | Urgent clinical review | Reasoning + escalation |
| 80–100 | CRITICAL | Autonomous escalation | Reasoning + full dispatch |

(Boundaries are applied as ≤ 29, ≤ 49, ≤ 69, ≤ 79.)

### Supporting outputs

- **MEWS cross-check**: heart rate (>130 or <40: 3; 111–130: 2; 41–50 or 101–110: 1), respiratory rate (>30 or <9: 3; 9–14 or 21–29: 1), temperature (>38.5 or <35: 2). Blood pressure is not available. MEWS is flagged at 5 or more, with a review flag if the main score is below 60.
- **HOLD log**: ELEVATED and WARNING readings without an override are stored with a watch condition (`hold:{pid}:latest`, last 50 in `hold:{pid}:history`).
- **Explanation text**: a plain-language narrative of the top contributors and the band meaning.

---

## ML Model — Isolation Forest

| Item | Value |
|---|---|
| Features (7) | heart rate, respiratory rate, SpO₂, temperature, HRV, stress score, steps per hour |
| Normalisation | `(hr−40)/160`, `(rr−6)/34`, `(spo2−80)/20`, `(temp−34)/8`, `hrv/100`, `stress/100`, `min(steps, 8000)/8000` |
| Missing values | 72, 16, 98, 37, 55, 25, 2000 respectively |
| Training data | 2,000 synthetic normal rows, seed 42, noise σ = 0.02 |
| Model | `n_estimators=100`, `contamination=0.05` |
| Validation | 200 abnormal rows (115, 26, 91, 39.2, 22, 85, 0) should score above 0.7 |
| Saved artifact | `{model, raw_min, raw_max}` |
| Score | `1 − (raw − raw_min) / (raw_max − raw_min)`, clipped to 0–1 |

Train with `python app/ml/train_isolation_forest.py` from `backend/`. If the file is missing, the server still starts and `/health` reports `not_loaded`.

---

## LLM Reasoning Engine

Runs only for HIGH and CRITICAL assessments.

| Tier | Provider | Settings |
|---|---|---|
| 1 | Claude `claude-opus-4-5` | Extended thinking (budget 10,000), `max_tokens` 16,000, temperature 1, timeout 8 s, interleaved-thinking beta header |
| 2 | Gemini `gemini-2.0-flash` | Temperature 0.3, 2,048 tokens, JSON output, timeout 6 s |
| 3 | Rule fallback | Deterministic, no network |

If Claude reports confidence below **0.55**, the rule-based result is used and labelled `LLM_LOW_CONFIDENCE`. Decision sources: `LLM_CLAUDE`, `LLM_GEMINI`, `RULE_BASED`, `LLM_LOW_CONFIDENCE`.

**Prompt input**: vitals with flags, age and chronic condition, score breakdown, top five contributors, trends and context.

**Expected JSON output**: `reasoning_summary`, `confidence`, `differential_diagnoses` (`diagnosis`, `probability`, `supporting_evidence`, `against_evidence`, `clinical_source`), `recommended_actions` (`action`, `urgency` of `IMMEDIATE` / `URGENT` / `MONITOR`, `rationale`), `considered_and_discarded`.

**Rule fallback probabilities**

| Pattern | p | Override | p |
|---|---|---|---|
| SIRS | 0.72 | Lethal rhythm | 0.90 |
| Hypoxic episode | 0.68 | ST elevation | 0.87 |
| Distributive shock | 0.65 | SpO₂ critical | 0.88 |
| Autonomic collapse | 0.60 | Severe tachycardia | 0.82 |
| Respiratory failure | 0.75 | Hyperthermia | 0.85 |
| Multi-system stress | 0.55 | Respiratory + SpO₂ | 0.86 |
| Unclassified | 0.50 | Fall, unresponsive | 0.80 |

Overall confidence without an override is 0.52 / 0.65 / 0.78 / 0.88 for 0 / 1 / 2 / 3+ syndromes; with an override it is 0.65 / 0.78 / 0.88 for 0 / 1 / 2+.

Results are stored in `reasoning:{pid}:latest` and `reasoning:{pid}:history` (last 20), and `REASONING_COMPLETE` is published.

---

## Escalation Engine

| Path | Trigger | Actions | Audited |
|---|---|---|---|
| **CRITICAL** | CRITICAL band or any hard override | In parallel: SMS, email, FCM push and voice call (10 s each) and EMS dispatch (own 40 s budget). Publishes `EMERGENCY_DISPATCHED` | Yes |
| **HIGH** | HIGH band | Calendly link first, then SMS and email | Yes |
| **FALL** | Fall event with a band below HIGH | Fall protocol | Yes |
| **NONE** | NOMINAL, ELEVATED, WARNING | No actions | No |

Action statuses: `SUCCESS`, `FAILED`, `SKIPPED`, `PENDING`, `SUPPRESSED_COOLDOWN`. A missing credential or contact, or a disabled channel, produces `SKIPPED`.

If EMS is still retrying when the 10 s notification window closes, the escalation records EMS as `PENDING` and the final outcome is written as a second audit row (`EMS_FOLLOW_UP`). Both rows carry the same `escalation_id`, so one incident is one group: `GET /api/v1/audit/incident/{escalation_id}` returns the escalation and its follow-up together, and every audit entry includes its `escalation_id`.

### Alert cooldown

| Situation (same patient, inside the window) | Result |
|---|---|
| HIGH after HIGH or CRITICAL | Suppressed |
| CRITICAL after HIGH | **Fires** |
| CRITICAL after CRITICAL | Suppressed |
| A hard override type not yet alerted in the window | **Fires** (new clinical information) |
| Fall after a HIGH alert | **Fires** as a fall (falls are tracked separately) |
| Every notification attempt failed, or the fall was a false positive | Cooldown released |
| Redis error while checking | Fires |

The window starts when an alert fires and is not extended by suppressed readings. Each suppressed escalation is written to the audit log with status `SUPPRESSED_COOLDOWN`.

Rule-based recommended actions are: for CRITICAL, EMS dispatch, notify contacts and hospital pre-arrival notice (immediate); for HIGH, contact the emergency contacts and book an appointment within 2 hours (urgent).

### Fall protocol

The protocol runs as a background task, so readings keep flowing during both waits. Only one runs per patient; its audit row is written when it ends. A CRITICAL reading during the countdown escalates immediately, and the countdown then does not send EMS a second time.

```
POSSIBLE_FALL
   │  30 s observation window, steps checked every 2 s
   ├── any steps > 0 in the last 3 ──► false positive, stop
   ▼
CONFIRMED_FALL ──► SMS + FCM
   │  60 s acknowledgement countdown
   ├── acknowledged ──► EMS skipped
   └── no response  ──► EMS dispatch
```

Acknowledge with `POST /api/v1/fall/{patient_id}/acknowledge`.

### Notification channels

| Channel | Details |
|---|---|
| SMS | Twilio REST, one message per contact, up to 320 characters, includes a map link |
| Voice | Twilio SDK, spoken TwiML message (voice `alice`) |
| Email | Resend, HTML report with colour-coded vitals, syndromes, trends, reasoning, a 500-character excerpt of Claude's thinking, diagnoses and actions |
| Push | Firebase Cloud Messaging HTTP v1, to the token registered for the patient |

Recipients are the environment contacts merged with those added in the Settings page.

### EMS dispatch

With `EMS_API_URL` empty, dispatch is **mocked** and reports success. The whole dispatch, including fallback, has a 40 s budget. Otherwise a payload (incident type `FALL_AND_UNRESPONSIVE` or `MEDICAL_EMERGENCY`, location, vitals, score, reasoning and more) is posted with a 5 s timeout, three attempts (backoff 0 / 2 / 4 s), then a Twilio voice call to the first contact as a fallback.

### Appointments

Automatic booking needs both `CALENDLY_API_TOKEN` and `CALENDLY_EVENT_TYPE_URI`. It creates a single-use scheduling link (`max_event_count: 1`) with placeholder patient details (`Patient {pid}`, `patient-{pid}@sentinel.local`) and the reason. The patient picks the time on Calendly.

---

## API Reference

Base URL: `http://localhost:8000`. Every route except `/health` and `/api/v1/auth/login` needs `Authorization: Bearer <token>` (see [Authentication and Roles](#authentication-and-roles)). CORS is limited to `CORS_ALLOWED_ORIGINS`.

### Authentication

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/auth/login` | `{email, password}` → `{access_token, token_type, expires_in, user}` |
| GET | `/api/v1/auth/me` | Current user |
| GET / POST | `/api/v1/auth/users` | Admin: list; create `{email, password, role, full_name}` |
| PATCH | `/api/v1/auth/users/{id}` | Admin: `{role?, is_active?, password?}` |

### Metrics

| Method | Path | Notes |
|---|---|---|
| GET | `/metrics` | Prometheus text. Admin or Technician token, or the static `METRICS_TOKEN` (see [Observability and Metrics](#observability-and-metrics)) |
| GET | `/api/v1/system/summary` | The same counters as JSON, for the System Health page; any signed-in role |

### Health

`GET /health` returns:

| Field | Values |
|---|---|
| `status` | `ok` |
| `redis` | `connected` / `disconnected` (the only live check) |
| `isolation_forest` | `loaded` / `not_loaded` |
| `claude_api`, `gemini_api`, `twilio`, `calendly` | `configured` / `missing_key` |
| `sendgrid` | `configured` / `missing_key` (actually checks `RESEND_API_KEY`) |
| `database` | `configured` / `default_url` |
| `serp_api` | `configured` / `osm_only` |
| `ems` | `mock` / `configured` |

### Vitals

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/vitals/ingest` | Queues a canonical reading; returns `status`, `reading_id`, `patient_id`, `timestamp` |
| POST | `/api/v1/vitals/ingest/{adapter}` | Queues one record in an adapter's format, e.g. `flat-telemetry` |
| GET | `/api/v1/vitals/latest/{patient_id}` | Latest cached reading; 404 if none in the last 30 s |
| POST | `/api/v1/fall/{patient_id}/acknowledge` | 200 / 404 / 503 |
| WS | `/ws/vitals/{patient_id}` | Streams readings; 30 s silence raises `WEARABLE_DISCONNECTED`; bad input returns `{"error": "invalid_reading", "detail": ...}` |

Example:

```bash
curl -X POST http://localhost:8000/api/v1/vitals/ingest \
  -H "Content-Type: application/json" \
  -H "X-Ingest-Key: $INGEST_API_KEY" \
  -d '{
    "reading_id": "R-001",
    "patient_id": "P01",
    "session_id": "S-001",
    "timestamp": "2025-01-15T08:00:00Z",
    "heart_rate": 118,
    "respiratory_rate": 24,
    "spo2": 91,
    "body_temperature": 38.6,
    "hrv_ms": 24,
    "stress_score": 78,
    "ecg_rhythm": "NORMAL",
    "activity_context": "RESTING",
    "signal_quality": 96
  }'
```

### Simulator

| Method | Path | Body / result |
|---|---|---|
| POST | `/api/v1/simulator/start` | `{patient_id, csv_file, interval_seconds = 0.5, loop = true}`; 409 already running, 400 path traversal, 404 file missing |
| POST | `/api/v1/simulator/stop` | `{patient_id}` |
| GET | `/api/v1/simulator/status/{patient_id}` | `patient_id`, `ticks_sent`, `elapsed_seconds`, `current_row_index`, `total_rows`, `is_running` |

### Audit

| Method | Path | Notes |
|---|---|---|
| GET | `/api/v1/audit?limit=50` | Recent entries (`offset` is accepted but ignored) |
| GET | `/api/v1/audit/patient/{patient_id}/latest?limit=10&offset=0` | Per patient |
| GET | `/api/v1/audit/incident/{escalation_id}` | Every audit row of one incident (escalation plus late EMS outcome), oldest first |
| GET | `/api/v1/audit/feedback/stats?start=&end=` | False-positive rates by patient, ward and syndrome (see [Clinician Feedback Loop](#clinician-feedback-loop)) |
| GET | `/api/v1/audit/export?start=&end=&patient_id=&ward_id=&format=csv\|json` | Admin only; see [Audit Export and Compliance](#audit-export-and-compliance) |
| GET | `/api/v1/audit/{entry_id}` | Single entry |
| POST | `/api/v1/audit/{entry_id}/feedback` | Doctor or Nurse: `{label: TRUE_POSITIVE\|FALSE_POSITIVE\|UNCERTAIN, note?}` |

List responses are `{count, entries}`. The JSON fields (`vitals_snapshot`, `syndromes_fired`, `trends_fired`, `differential_diagnoses`) are returned as JSON strings.

### Settings

| Method | Path | Body | Result |
|---|---|---|---|
| GET | `/api/v1/settings/contacts` | — | `{numbers, emails}` (env plus Redis, de-duplicated) |
| POST / DELETE | `/api/v1/settings/contacts/number` | `{value}` | `added` / `removed` |
| POST / DELETE | `/api/v1/settings/contacts/email` | `{value}` | `added` / `removed` |
| POST | `/api/v1/settings/fcm-token` | `{patient_id, device_token}` | `registered` |
| POST | `/api/v1/settings/test-sms` | `{to_number, message?}` | `queued` |
| POST | `/api/v1/settings/test-email` | `{to_email, subject?, message?}` | `sent` |
| POST | `/api/v1/settings/book-appointment` | `{patient_id, patient_name, patient_email, reason, notes?, event_type_uri?}` | `{status: "scheduled", booking_url, patient}` |
| GET | `/api/v1/settings/calendly-event-types` | — | `{status: "ok", event_types: [{uri, name, duration, slug, color}]}` |

Failures in these routes return HTTP 200 with `status: "error"` and a `detail` message.

### Configuration

See [Per-Customer Configuration](#per-customer-configuration).

### Nearby doctors

`GET /api/v1/doctors/nearby` — see [Nearby Doctors](#nearby-doctors).

---

## Data Models

### `VitalReading` (input)

| Field | Required | Notes |
|---|---|---|
| `reading_id`, `patient_id`, `session_id`, `timestamp` | Yes | |
| `heart_rate`, `respiratory_rate`, `spo2` | No | |
| `ecg_rhythm` | No | `NORMAL`, `AFIB`, `VT`, `VF`, `UNKNOWN` |
| `ecg_st_deviation_mm`, `ecg_qtc_ms` | No | |
| `body_temperature` | No | °C |
| `sleep_efficiency`, `deep_sleep_pct`, `rem_pct` | No | percent |
| `hrv_ms`, `stress_score` | No | |
| `fall_event` | No | `NONE` (default), `POSSIBLE_FALL`, `CONFIRMED_FALL` |
| `steps_per_hour` | No | |
| `activity_context` | No | `RESTING`, `SEDENTARY`, `ACTIVE`, `VIGOROUS` |
| `age`, `gender`, `weight_kg`, `has_chronic_condition` | No | |
| `latitude`, `longitude` | No | |
| `location_stale` | No | default `true`; send `false` to have location used |
| `source`, `signal_quality` | No | |

Other models: `ProcessedReading`, `RiskAssessment`, `SL1Result`–`SL5Result`, `MEWSResult`, `HOLDLogEntry`, `ScoreContributor`, `LLMReasoning`, `DifferentialDiagnosis`, `RecommendedAction`, `ActionResult`, `EscalationResult`, `EscalationPath`.

---

## Database

Tables are created at startup; new `audit_log` columns are added to existing databases in place. Pool size 10, overflow 20.

| Table | Purpose |
|---|---|
| `audit_log` | Insert-only escalation record (index `ix_audit_patient_time`) |
| `users` | Accounts: email, name, scrypt password hash, role, active flag |
| `clinical_config` | Overrides per scope (`hospital`, `ward`, `patient`) with revision and editor |
| `patient_ward` | Which ward each patient is on |

`audit_log` columns:

| Group | Columns |
|---|---|
| Identity | `id`, `patient_id`, `session_id`, `reading_id`, `escalated_at` |
| Assessment | `final_score`, `shal_band`, `hard_override_active`, `hard_override_type` |
| Reasoning | `decision_source`, `reasoning_summary`, `llm_thinking_chain`, `differential_diagnoses`, `confidence` |
| Actions | `ems_dispatched`, `sms_sent`, `email_sent`, `fcm_sent`, `appointment_booked`, `ems_response_code`, `appointment_id`, `actions_latency_ms` |
| Context | `vitals_snapshot`, `syndromes_fired`, `trends_fired`, `fall_event_type`, `config_applied` (e.g. `hospital@2,ward:icu@1`), `escalation_status` (`DISPATCHED`, `SUPPRESSED_COOLDOWN`, `EMS_FOLLOW_UP`) |

There is no column for the voice call.

---

## Redis Keys and Channels

| Key | Purpose |
|---|---|
| `vitals:{pid}:{vital}:window` | Sliding window |
| `vitals:{pid}:last_valid:{vital}` | Interpolation source |
| `session:{pid}:{sid}:hrv_baseline` | HRV baseline |
| `sentinel:vitals:{pid}:latest` | Latest raw reading (30 s) |
| `hold:{pid}:latest`, `hold:{pid}:history` | HOLD log |
| `reasoning:{pid}:latest`, `reasoning:{pid}:history` | Reasoning results |
| `fall:{pid}:state`, `:possible_fall_at`, `:confirmed_at`, `:acknowledged` | Fall protocol (acknowledgement lives 120 s) |
| `device:{pid}:fcm_token` | Push token |
| `cooldown:{pid}:{HIGH,CRITICAL,FALL}`, `cooldown:{pid}:CRITICAL:{override}` | Alert cooldown (TTL = window) |
| `ems:{pid}:dispatched_at` | Last successful EMS dispatch (600 s) |
| `sentinel:emergency_numbers`, `sentinel:emergency_emails` | Contacts added in the UI |
| `sentinel:osm:{lat}:{lng}:{radius}` | OpenStreetMap cache (300 s) |
| `sentinel:serp:{osm_id}` | Ratings cache (3600 s) |

| Channel | Events |
|---|---|
| `vitals:processed:{pid}` | Processed readings |
| `actions:{pid}` | `HARD_OVERRIDE_DETECTED`, `REASONING_COMPLETE`, `EMERGENCY_DISPATCHED`, `POSSIBLE_FALL_DETECTED`, `FALL_FALSE_POSITIVE`, `FALL_CONFIRMED`, `FALL_ACKNOWLEDGED`, `WEARABLE_DISCONNECTED` |

---

## Frontend

The dashboard lives in `frontend/Asset-Manager/artifacts/mockup-sandbox`.

### How routing works

There is no router library. `mockupPreviewPlugin.ts` scans `src/components/mockups/**/*.tsx` (skipping names that start with `_`), writes `src/.generated/mockup-components.ts`, and watches for added or removed files. `App.tsx` maps `/preview/<path>` to the matching component and loads it lazily. The generated file should not be edited by hand.

### Backend connection

`src/lib/sentinelApi.ts` uses relative URLs. Vite proxies `/api` to `http://localhost:8000` and `/ws` to `ws://localhost:8000`. `/health` is proxied too. Every API call carries the bearer token; a 401 returns the user to Login. The proxy applies to `pnpm dev`; a production build needs its own reverse proxy.

Functions: `login`, `getToken`, `clearSession`, `fetchAuditLog`, `fetchPatientLatest`, `fetchHealth`, `startSimulator`, `stopSimulator`, `fetchSimulatorStatus`, `fetchContacts`, `addContactNumber`, `removeContactNumber`, `addContactEmail`, `removeContactEmail`, `sendTestSms`, `sendTestEmail`, `bookAppointment`, `fetchLatestVitals`, `fetchCalEventTypes`, `fetchNearbyDoctors`.

### Pages

All paths start with `/preview/sentinel/`. A shared sidebar (`_SentinelNav.tsx`) links the pages and shows the signed-in user.

#### `Login`

Email and password sign-in against the backend. The token and user profile are kept in `localStorage`. Accounts are created by an Admin through the API; there is no self-registration. Pages using the shared layout redirect here without a token.

#### `Dashboard`

| Element | Behaviour |
|---|---|
| Simulator panel | Status every 2 s, progress, Restart and Stop, fixed to `P01` / `dataset.csv` |
| Alert banner | Shown for HIGH, CRITICAL or fall entries; opens the explanation drawer |
| Risk orb and band | From the newest audit entry (polled every 3 s) |
| Vital network, ECG strip, vital cards | Latest vitals (polled every 2 s). The ECG waveform is drawn from the heart rate; it is not recorded ECG data |
| ECG, sleep, activity, location cards | Rhythm, ST, QTc, sleep, stress, steps, signal quality, GPS with a Google Maps link |
| Explanation panel | Score breakdown, vital triggers, syndromes, trends, differentials, narrative |
| Decision log | Last 10 audit entries; click for the full drawer |

The explanation drawer covers: threshold breaches, clinical significance, AI reasoning chain, score breakdown, syndromes, trends, differential diagnoses and actions taken.

The per-layer **score breakdown is estimated in the browser** from the total and the number of syndromes and trends; the API does not return real layer values. Before any data arrives, the page shows animated placeholder numbers.

#### `AuditTrail`

Up to 100 entries, refreshed every 8 s. Search by patient, band or narrative; filter by ALL / CRITICAL / HIGH / WARNING / NOMINAL / FALL. Summary counts, plus expandable rows with identifiers, latency, narrative, reasoning chain, vitals snapshot, syndromes, trends, diagnoses, actions, override and fall details.

#### `SystemHealth`

Nine service cards, simulator status and the five latest audit events, refreshed every 10 s or on demand. Services show *Unknown* until the backend answers. The CPU, memory, response-time, pool and cache gauges are **static placeholder values**.

#### `NearbyDoctors`

Choose a patient, a radius (500 m to 20 km) and any of ten syndromes (pre-selected from the latest audit entry), then search. Shows ranked cards with distance, hours, rating, score breakdown, directions, call and website links, and an OpenStreetMap link.

#### `Settings`

- **Emergency Contacts**: list, add and remove numbers and emails; send a test SMS or email.
- **Book Appointment**: choose a Calendly event type and reason, then generate, open or copy a booking link.
- **Profile**: read-only name, role and email from the account.

### Workspace template packages

These came with the Replit scaffold and are **not used** by SENTINEL:

| Package | Contents |
|---|---|
| `artifacts/api-server` | Express 5 server with a single `GET /api/healthz` (port 8080 on Replit). Its `dev` script uses Unix environment syntax |
| `lib/api-spec` | OpenAPI 3.1 spec for that endpoint and Orval code generation |
| `lib/api-zod`, `lib/api-client-react` | Generated Zod schema and React Query hook |
| `lib/db` | Drizzle ORM setup with an empty schema |
| `scripts` | A hello-world script and a post-merge hook |

`replit.md` describes this template. Some of it is out of date; for example, the root `package.json` defines no `build` or `typecheck` scripts.

---

## Nearby Doctors

### Request

| Parameter | Default | Notes |
|---|---|---|
| `patient_id` | `P01` | Used to find a location when `lat`/`lng` are omitted |
| `lat`, `lng` | — | Explicit location |
| `radius_m` | 5000 | 500–50000 |
| `syndromes` | — | Comma-separated |
| `limit` | 10 | 1–25 |

Errors: 422 if no location is available, 502 if Overpass fails.

### How it works

1. Queries OpenStreetMap Overpass for `doctors`, `clinic`, `hospital` and `pharmacy` amenities and `healthcare=doctor`. An identifying `User-Agent` is sent, because Overpass rejects the default one with 406.
2. Caches results for 5 minutes.
3. If `SERP_API_KEY` is set, adds Google Maps ratings for the 12 closest results (cached 1 hour).
4. Scores each facility:

| Component | Points |
|---|---|
| Proximity | up to 40, linear |
| Rating | `rating / 5 × 20` |
| Specialisation | 30 / 18 / 9 / 9 by position in the relevant list; baseline 3 |
| Completeness | 2.5 each for four data fields |

5. Sorts rated facilities first (by rating, then score).

### Syndrome to specialisation map

| Syndrome key | Specialisations |
|---|---|
| `SIRS_EARLY_SEPSIS` | internal medicine, intensive care, emergency, general |
| `RESPIRATORY_FAILURE` | pulmonology, intensive care, emergency, internal medicine |
| `HYPOXIC_EPISODE` | pulmonology, cardiology, emergency, intensive care |
| `DISTRIBUTIVE_SHOCK` | intensive care, cardiology, internal medicine, emergency |
| `AUTONOMIC_COLLAPSE` | neurology, cardiology, intensive care, internal medicine |
| `MULTI_SYSTEM_STRESS` | internal medicine, endocrinology, intensive care, general |
| `ECG_VT_VF`, `ECG_STEMI` | cardiology, emergency, intensive care, internal medicine |
| `FALL_UNRESPONSIVE` | neurology, orthopaedics, emergency, traumatology |
| `TEMP_HYPERPYREXIA` | infectious diseases, internal medicine, emergency, intensive care |

### Response

`patient_location`, `radius_m`, `syndromes`, `relevant_specialties`, `total_found`, `ranked_doctors`, `fetch_time_ms`, `source`, `serp_enriched`, `osm_cache_hit`. Each facility has `name`, `amenity_type`, `amenity_label`, `specialization`, `address`, `phone`, `website`, `opening_hours`, `wheelchair_accessible`, `lat`, `lng`, `osm_id`, `osm_url`, `google_maps_url`, `distance_km`, `rating`, `reviews_count`, `score`, `score_breakdown`.

Data © OpenStreetMap contributors.

### Standalone experiment (`doctors/`)

An earlier prototype, separate from the backend.

| File | Purpose |
|---|---|
| `fetch_doctors.py` | CLI: `lat lng radius syndromes...` (defaults 18.9388, 72.8354, 5000, `SIRS_EARLY_SEPSIS`). Proximity uses a fixed 10 km scale and ratings are 0. It sends no `User-Agent`, so Overpass may reject it |
| `server.py` | Small server on port 8080: `GET /doctors` and `GET /` (the `index.html` it serves is not in the repository) |
| `test_read.py` | Queries that server |
| `read_real.py` | Reads a UTF-16 `output_real.json` that is not in the repository |
| `README.md` | Its own notes (mentions a `requirements.txt` that is not in the repository) |

---

## Dataset and Simulator

`data/dataset.csv`: 1,000 synthetic rows, 28 columns, 10 patients with 100 rows each.

**Columns**: `reading_id`, `patient_id`, `session_id`, `timestamp`, `heart_rate_bpm`, `respiratory_rate`, `spo2_percent`, `ecg_rhythm`, `ecg_st_deviation_mm`, `ecg_qtc_ms`, `temperature_celsius`, `sleep_efficiency_pct`, `deep_sleep_pct`, `rem_pct`, `hrv_rmssd_ms`, `stress_score`, `fall_event`, `steps_per_hour`, `activity_level`, `age`, `gender`, `weight_kg`, `has_chronic_condition`, `latitude`, `longitude`, `location_stale`, `source`, `signal_quality_pct`

### Patients

| ID | Age / sex | Chronic | Scenario | City |
|---|---|---|---|---|
| P01 | 28 M | No | Normal | Mumbai |
| P02 | 45 F | No | Normal | Delhi |
| P03 | 62 M | Yes | Elevated risk | Bengaluru |
| P04 | 55 F | Yes | Elevated risk | Kolkata |
| P05 | 70 M | Yes | Critical vitals event | Hyderabad |
| P06 | 38 F | No | Critical vitals event | Ahmedabad |
| P07 | 75 M | Yes | Critical (VT / AFIB) | Chennai |
| P08 | 80 F | Yes | Fall event | Pune |
| P09 | 67 M | Yes | Fall event | Lucknow |
| P10 | 52 F | No | Elevated risk | Surat |

Non-fall scenarios progress through rows 1–20, 21–40, 41–70 and 71–100. Fall scenarios are normal for rows 1–30, report `POSSIBLE_FALL` at row 31, `CONFIRMED_FALL` for rows 32–62, and stay unresponsive from row 63. Location goes stale late in the fall sequence.

### Value ranges

| Field | Min | Max | Field | Min | Max |
|---|---|---|---|---|---|
| Heart rate | 45.1 | 155.4 | HRV | 9.3 | 73.6 |
| Respiratory rate | 8.9 | 34.9 | Stress | 6.9 | 89.9 |
| SpO₂ | 80.4 | 100 | Steps/hour | 0 | 544 |
| Temperature | 35.7 | 39.4 | Signal quality | 62 | 100 |
| ST deviation | −0.21 | 0.43 | QTc | 360 | 518.2 |

Rhythms: `NORMAL_SINUS` 578, `TACHYCARDIA` 266, `AFIB` 68, `BRADYCARDIA` 68, `VT` 14, `PVC` 6. Falls: `NONE` 860, `POSSIBLE_FALL` 2, `CONFIRMED_FALL` 138. Activity: `LIGHT` 530, `SEDENTARY` 452, `MODERATE` 18.

The dataset contains no vigorous activity, no ST elevation above 1 mm and no temperature above 40 °C, so the vigorous suppressor and the ST-elevation and hyperthermia overrides are not exercised by replay.

### Simulator value mapping

The CSV column mapping lives in `backend/app/ingestion/csv_row.py`.

| CSV value | Model value |
|---|---|
| `NORMAL_SINUS` | `NORMAL` |
| `TACHYCARDIA`, `BRADYCARDIA`, `STEMI_PATTERN`, `PVC` | `UNKNOWN` |
| `LIGHT` | `RESTING` |
| `MODERATE` | `ACTIVE` |

The simulator overwrites `patient_id` with the one you start it with. The automatic replay therefore feeds all ten patients' rows into `P01`.

### Regenerating

`data/generate_dataset.py` uses seed 42 and 5-second spacing from 2025-01-15 08:00. Its output path is hardcoded to `D:/Hackanova/data/dataset.csv`; change it before running.

---

## Per-Customer Configuration

A hospital adapts SENTINEL through stored configuration instead of code changes.

### Resolution order

`built-in defaults → hospital → the patient's ward → patient`

| Setting | How layers combine |
|---|---|
| `sl1_thresholds` | Per vital: the vital's whole band list is replaced |
| `band_cutoffs` | All four values together (`nominal_max < elevated_max < warning_max < high_max < 100`) |
| `sl3_criteria` | Field by field within a syndrome |
| `channels` | Channel by channel: `sms`, `voice`, `email`, `fcm`, `ems`, `calendly` (all `true` by default) |

Vital readings carry no ward, so wards are assigned to patients through the API. Unknown keys are rejected. Changes made through the API apply to the next reading; with several backend instances, the others pick them up within 30 s. If the database cannot be read, the last known configuration is used, and a patient never seen before gets the defaults. Each audit row records the layers and revisions that scored it.

### Endpoints (Admin only)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/config` | All stored overrides |
| GET | `/api/v1/config/defaults` | Built-in defaults (a good template) |
| GET / PUT / DELETE | `/api/v1/config/hospital` | Hospital-wide overrides |
| GET / PUT / DELETE | `/api/v1/config/wards/{ward_id}` | Ward overrides |
| GET / PUT / DELETE | `/api/v1/config/patients/{patient_id}` | Patient overrides |
| GET | `/api/v1/config/patients/{patient_id}/effective` | Resolved configuration and its layers |
| PUT / DELETE | `/api/v1/config/patients/{patient_id}/ward` | Assign `{ward_id}` / remove |

`PUT` replaces the whole override document for that scope.

### Example: a COPD ward without Calendly

```bash
curl -X PUT http://localhost:8000/api/v1/config/wards/copd \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "sl1_thresholds": {"spo2": [
      {"points": 3, "ranges": [{"lt": 84}]},
      {"points": 1, "ranges": [{"gte": 84, "lt": 88}]}
    ]},
    "channels": {"calendly": false}
  }'

curl -X PUT http://localhost:8000/api/v1/config/patients/P03/ward \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"ward_id": "copd"}'
```

An SL1 band is `{points: 1-3, ranges: [...]}`; a range uses `gt`/`gte` and `lt`/`lte`. The first matching band wins, and no match scores 0.

**Disabling every alert channel needs explicit confirmation.** A write that would leave a hospital, ward or patient with none of `sms`, `voice`, `email`, `fcm` and `ems` enabled (counting the layers it is applied over; `calendly` only books a follow-up and does not count) is rejected with `422` unless that same document includes `"all_channels_disabled_confirmed": true`. The check covers every patient the change affects, so a hospital-wide write is checked against stored ward and patient documents too. The flag is stored with the document, so the intent is on record.

```bash
curl -X PUT http://localhost:8000/api/v1/config/patients/P03   -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json"   -d '{"channels": {"sms": false, "voice": false, "email": false, "fcm": false, "ems": false},
       "all_channels_disabled_confirmed": true}'
```

### What is not configurable

Hard overrides and threshold flags (SignalProcessor), SL1 weights, SL2 modifiers, syndrome point values, SL4 trends, SL5, MEWS, the HOLD watch-condition thresholds (other than SIRS) and LLM prompts. **In particular, a ward that tolerates low SpO₂ still gets the SpO₂ < 85% hard override.**

---

## Ingestion Adapters

`backend/app/ingestion/` is the boundary between outside formats and the pipeline.

| Adapter | Source |
|---|---|
| `RestJsonAdapter` | `POST /api/v1/vitals/ingest` |
| `WebSocketJsonAdapter` | `WS /ws/vitals/{patient_id}` |
| `CsvRowAdapter` | Simulator CSV replay |
| `FlatTelemetryAdapter` | `POST /api/v1/vitals/ingest/flat-telemetry` (example third-party format) |

### Contract

An adapter subclasses `VitalsSourceAdapter` and implements `to_fields(payload)`; the base class's `normalize()` validates the result as a `VitalReading` or raises `AdapterError` (HTTP 422). Absent or unreadable measurements become `None`, never 0. Payloads that cannot be trusted as a whole are rejected.

### The flat telemetry example

| Source key | Canonical field | Conversion |
|---|---|---|
| `dev`, `seq`, `subject` | `reading_id`, `session_id`, `patient_id` | Required |
| `ts_ms` | `timestamp` | Unix milliseconds |
| `pulse`, `breaths` | `heart_rate`, `respiratory_rate` | Strings accepted |
| `ox_sat` | `spo2` | Fraction × 100 (values above 1 rejected) |
| `temp_c` or `temp_f` | `body_temperature` | °F converted |
| `rmssd_s` | `hrv_ms` | Seconds × 1000 |
| `steps_5m` | `steps_per_hour` | × 12 |
| `motion` | `activity_context` | `still`, `sit`, `walk`, `run` |
| `rhythm` | `ecg_rhythm` | `sinus`, `afib`, `vtach`, `vfib`; others `UNKNOWN` |
| `evt` | `fall_event` | `fall_suspected`, `fall`; unrecognised codes rejected |
| `link_q` | `signal_quality` | Fraction × 100 |
| `gps` | `latitude`, `longitude` | `"lat,lng"` |

Converted values are rounded to NEWS2 recording precision so unit conversion cannot land in a threshold gap.

### Adding an integration

1. Create a subclass in `app/ingestion/` with a unique `name`.
2. Add it to `HTTP_ADAPTERS` in `app/ingestion/__init__.py`.
3. It is served at `POST /api/v1/vitals/ingest/{name}`; nothing in the pipeline changes.

HL7 v2 or FHIR sources that arrive over their own transport (MLLP, subscriptions) would also need a listener that feeds the adapter.

---

## Authentication and Roles

JWT bearer tokens (HS256), passwords hashed with scrypt. The account is re-read on each request, so deactivation and role changes apply at once.

| Capability | Admin | Doctor | Nurse | Technician |
|---|:-:|:-:|:-:|:-:|
| Latest vitals, audit log, nearby facilities | ✔ | ✔ | ✔ | |
| Acknowledge a fall | ✔ | ✔ | ✔ | |
| Book appointments | ✔ | ✔ | ✔ | |
| View emergency contacts | ✔ | ✔ | ✔ | ✔ |
| Change emergency contacts | ✔ | ✔ | | |
| Register push device tokens | ✔ | ✔ | ✔ | ✔ |
| Simulator status | ✔ | ✔ | ✔ | ✔ |
| Start / stop simulator | ✔ | | | ✔ |
| Send test SMS / email | ✔ | | | ✔ |
| Ingest vitals with a user token | ✔ | | | ✔ |
| Give feedback on an escalation | | ✔ | ✔ | |
| View feedback statistics | ✔ | ✔ | ✔ | |
| Export the audit log | ✔ | | | |
| Read `/metrics` | ✔ | | | ✔ |
| System Health summary (counters only) | ✔ | ✔ | ✔ | ✔ |
| Configuration | ✔ | | | |
| Manage users | ✔ | | | |

Judging whether an alert was right is a clinical call, so Admins cannot submit feedback. Technicians operate the system but see no patient data. Devices use `X-Ingest-Key`, which grants ingestion only. The WebSocket accepts that header or an `Authorization` header from an ingest-capable user. An Admin cannot disable or demote their own account.

---

## Clinician Feedback Loop

A clinician can record whether a past escalation was justified. This is a **hook for feeding field learnings back into the scoring and configuration system. It does not change anything by itself:** nothing reads this feedback at run time, the Isolation Forest model is **not** retrained, and no threshold moves automatically. It captures structured feedback so that a person can decide whether the scoring needs tuning.

```bash
# Doctor or Nurse
curl -X POST http://localhost:8000/api/v1/audit/42/feedback \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"label": "FALSE_POSITIVE", "note": "Chest strap had slipped"}'
```

| Label | Meaning |
|---|---|
| `TRUE_POSITIVE` | The alert was warranted |
| `FALSE_POSITIVE` | The alert was not warranted |
| `UNCERTAIN` | The reviewer cannot tell |

- Only **Doctors and Nurses** can submit; Admins and Technicians cannot. The reviewer's email and the time are stored.
- Only an **original escalation** can be reviewed. For a suppressed repeat (`SUPPRESSED_COOLDOWN`) or a late EMS outcome (`EMS_FOLLOW_UP`), the API answers `409` and names the entry to review instead.
- The feedback is stored in four columns on the audit row (`feedback_label`, `feedback_note`, `feedback_by`, `feedback_at`). They are the only columns changed after insert. Existing databases gain them automatically at startup.
- A later review replaces an earlier one; there is no history. The note is free text that is not screened, so reviewers should not type identifying details into it.

`GET /api/v1/audit/feedback/stats` (Admin, Doctor, Nurse; optional `start` and `end`, ISO dates or datetimes) returns the overall figures and tables by patient, ward and syndrome. Each row has `escalations`, `reviewed`, `true_positive`, `false_positive`, `uncertain` and:

```
false_positive_rate = false_positive / (true_positive + false_positive)     # UNCERTAIN is left out; null until a call has been made
```

Read the figures with care: wards are each patient's **current** assignment, not the ward at the time of the alert; a reading that fired several syndromes counts once in each, so the syndrome tables add up to more than the total; and small `reviewed` counts are noise.

**How to use it for tuning.** Look for a syndrome or ward with a high false-positive rate *and* enough reviews, have a clinician decide what to change, then apply it through the [per-customer configuration](#per-customer-configuration) (SL1 bands, band cutoffs, SL3 criteria). That last step is deliberately manual and reviewed.

---

## Observability and Metrics

Beyond `/health`, the backend exposes operational metrics in Prometheus text format.

```bash
curl http://localhost:8000/metrics -H "Authorization: Bearer $METRICS_TOKEN"
```

```yaml
# prometheus.yml
scrape_configs:
  - job_name: sentinel
    metrics_path: /metrics
    authorization:
      credentials: <your METRICS_TOKEN>
    static_configs:
      - targets: ["localhost:8000"]
```

**Access.** An Admin or Technician bearer token works. A scraper cannot sign in, so setting `METRICS_TOKEN` (16+ characters) also accepts that static token on `/metrics` only. Without either, the answer is `401`.

| Series | Type | What it tells you |
|---|---|---|
| `sentinel_http_request_duration_seconds_window{route_group,quantile}` | gauge | p50 and p95 time to first response byte per route group (`audit`, `vitals`, `auth`, ...) over the window |
| `sentinel_http_requests_total{route_group,status_class}` | counter | Responses since start |
| `sentinel_db_pool_connections{state}` | gauge | Database connections `active`, `idle` and `overflow`; `sentinel_db_pool_size` is the configured size |
| `sentinel_redis_up`, `sentinel_redis_ping_seconds` | gauge | Whether the app's Redis client answered a PING made for this scrape, and how long it took |
| `sentinel_channel_actions_window{channel,outcome}` and `..._total` | gauge, counter | Outcomes (`success`, `failed`, `skipped`, `pending`) for `sms`, `voice`, `email`, `fcm`, `ems`, `calendly` |
| `sentinel_channel_success_ratio_window{channel}` | gauge | success / (success + failed). Skipped means not configured or disabled, so it is not counted as a failure |
| `sentinel_escalations_window{outcome}` and `sentinel_escalations_total{path,outcome}` | gauge, counter | Escalations `dispatched` versus `suppressed` by the alert cooldown |
| `sentinel_alert_suppression_ratio_window` | gauge | suppressed / (dispatched + suppressed) |

The window is `METRICS_WINDOW_SECONDS` (default 900). Route groups come from the route template, never the raw URL, so patient IDs never become labels. A late EMS outcome adds to the EMS counts but is not a second escalation, and an EMS dispatch still pending is counted as `pending` first and as its final outcome later.

**System Health page.** It reads `GET /api/v1/system/summary` (the same numbers as JSON, open to every role because it holds no patient data) and shows a success rate per channel, the suppression rate, the Redis ping, the database pool, and the number of escalations in the window, next to the existing `/health` cards.

**Limits.** The figures live in the process's memory: they reset on restart and are per instance. There is no query-level database latency, tracing, or ready-made alert rules.

---

## Audit Export and Compliance

`GET /api/v1/audit/export` (Admin only) downloads audit rows whose `escalated_at` falls in a range.

| Parameter | Notes |
|---|---|
| `start`, `end` | Required. ISO date or datetime. A bare `end` date includes that whole day. |
| `patient_id` | Optional |
| `ward_id` | Optional; patients **currently** assigned to that ward |
| `format` | `csv` (default) or `json` |

```bash
curl -o audit.csv "http://localhost:8000/api/v1/audit/export?start=2026-01-01&end=2026-01-31&ward_id=icu" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Rows are oldest first and include the feedback columns and the patient's ward. Ranges that match more than `AUDIT_EXPORT_MAX_ROWS` rows get `413`. CSV cells that start like a spreadsheet formula (`=`, `+`, `-`, `@`) are prefixed with `'`. Each export writes a warning log line with the user, filters and row count; that is an ordinary application log, not a tamper-evident record.

**[COMPLIANCE.md](COMPLIANCE.md)** is a short, honest gap list: what is simulated and what is real, what data is stored and for how long, what leaves the system, and what would have to change before real clinical use (encryption at rest, signed data-processing agreements, real audit-log immutability and more). It does not claim compliance with any standard.

---

## Testing

### Unit tests (no live services; fakeredis, SQLite and mocks)

```bash
cd backend
pytest tests --ignore=tests/e2e
```

| File | Tests | Covers |
|---|---|---|
| `test_signal_processor.py` | 10 | Interpolation, overrides, priority, HRV drop, activity, location |
| `test_scoring_engine.py` | 12 | Sublayers and bands; includes a slow F1 benchmark that skips without the CSV |
| `test_escalation_engine.py` | 12 | 8 engine tests and 4 fall-protocol tests |
| `test_audit_feedback.py` | 35 | Feedback permissions and rules, statistics, Admin export, migration |
| `test_auth.py` | 19 | Every route requires auth, role matrix, tokens, CORS, WebSocket |
| `test_channels.py` | 10 | Channel switches across all escalation paths |
| `test_clinical_config.py` | 70 | Default parity, validation, layering, runtime scoring, CRUD API |
| `test_contacts.py` | 4 | Merged recipients |
| `test_cooldown.py` | 13 | Suppression rules and audit status |
| `test_ems_budget.py` | 5 | Separate timeout budgets |
| `test_fall_background.py` | 6 | Non-blocking fall protocol |
| `test_fcm.py` | 6 | Token registration and push |
| `test_ingestion.py` | 26 | Adapters and ingestion routes |
| `test_llm_client.py` | 10 | Tiers, fallback and parsing |
| `test_metrics.py` | 20 | Recording, windows, Prometheus output, middleware, `/metrics` access |

`pytest.ini` sets `asyncio_mode = auto`, `pythonpath = .`, `testpaths = tests`, markers `slow` and `integration`, and live INFO logging.

`pytest-benchmark` is included in `backend/requirements.txt`.

### End-to-end tests (need the server on :8000, Redis and PostgreSQL; otherwise they skip)

```bash
pip install -r tests/e2e/requirements_test.txt
# the server must be running with JWT_SECRET, SENTINEL_ADMIN_EMAIL, SENTINEL_ADMIN_PASSWORD and INGEST_API_KEY set,
# and the same variables (plus DATABASE_URL / REDIS_URL) exported in the shell running pytest
pytest tests/e2e
```

The tests sign in as the bootstrap Admin and use `http://127.0.0.1:8000` (override with `E2E_BASE_URL`). They use `127.0.0.1` rather than `localhost` because on Windows `localhost` tries IPv6 first and the fallback adds 0.2 to 2 s per connection, which breaks the latency assertions. Last full run against real Redis 7 and PostgreSQL 15: 63 passed, 1 skipped. The simulator tests start background simulators; if a run is interrupted, stop them (`POST /api/v1/simulator/stop`) before rerunning, or `test_simulator_start` returns 409.

| File | Tests | Area |
|---|---|---|
| `test_01_health.py` | 6 | Health |
| `test_02_ingest.py` | 9 | Ingestion |
| `test_03_signal_processor.py` | 6 | Signal processing |
| `test_04_scoring.py` | 5 | Scoring |
| `test_05_llm_reasoning.py` | 6 | Reasoning |
| `test_06_escalation.py` | 8 | Escalation |
| `test_07_websocket.py` | 5 | WebSocket (one slow) |
| `test_08_simulator.py` | 7 | Simulator (the jump endpoint is not implemented, so that test skips) |
| `test_09_frontend_endpoints.py` | 9 | Endpoints used by the UI |
| `test_10_load.py` | 3 | Load (slow) |

Fixtures cover silent sepsis, normal, exercise, hard override, fall and low-signal scenarios. `run_single_scenario.py` runs the silent sepsis scenario as a script, and `tests/e2e/run_tests.bat` checks the server and Redis first. The test configuration looks for `backend/.env`.

> Run end-to-end tests with real notification credentials removed. They sign in with `SENTINEL_ADMIN_EMAIL` / `SENTINEL_ADMIN_PASSWORD` and skip if those are unset. Repeat escalations inside the cooldown window are now suppressed; set `ALERT_COOLDOWN_SECONDS=0` on the server if a scenario needs every one.

---

## Security Notes

- **Action required: a SerpAPI key was committed in `.env.example` in earlier commits.** The file now has a placeholder, but the key is still in git history. Revoke it in the SerpAPI dashboard and issue a new one; revoking is what actually protects you.
- No credentials are committed any more: `docker-compose.yml` and `tests/e2e/conftest.py` read the database password from `POSTGRES_PASSWORD` and fall back to a placeholder, and `.env.example` holds placeholders only. The old SerpAPI key and the old development database password remain in git history, so revoke the key and do not reuse that password.
- Set `JWT_SECRET` and serve everything over HTTPS; there is no TLS in the app.
- There is no login rate limiting or account lockout, no token revocation list (disable the account instead), and the browser keeps the token in `localStorage`.
- `/health` and `/docs` are public.
- **[COMPLIANCE.md](COMPLIANCE.md)** lists what is simulated, what is stored and sent where, and what must change before real clinical use. It claims no compliance. In particular, audit-log immutability is not enforced by the database.
- The Gemini key is sent as a URL query parameter, so keep request URLs out of logs.
- Patient vitals and location are sent to the configured third-party providers.

---

## Production Hardening (Changelog)

| Was | Now | Why it matters in a hospital |
|---|---|---|
| Contacts added in the UI were never alerted | Env and Redis contacts are merged at send time, also for the EMS voice fallback | Staff changes take effect without a redeploy |
| Every critical reading re-sent all alerts | Per-patient cooldown; suppressions audited | Alarm fatigue |
| Push always skipped | Redis client wired in; `POST /settings/fcm-token` | The channel works |
| Fall protocol stalled ingestion for ~90 s | Background task, one per patient; stale acknowledgements cleared; audited if interrupted by shutdown | Monitoring continues during a fall |
| Slow EMS could fail the whole CRITICAL dispatch | Separate budgets; late EMS result audited separately | One slow vendor cannot hide other outcomes |
| No authentication, open CORS | JWT, role matrix, origin allow-list, ingest key | Access control and minimum necessary access |
| No root `.gitignore` | Added | Secrets stay out of git |
| Diagnoses rendered blank; System Health showed fake "healthy" | Correct field names; `/health` proxied; unknown shown as unknown | The UI no longer misleads |
| Thresholds hardcoded | Layered configuration with audit provenance; default scores unchanged on all 1,000 dataset rows | Each customer's clinical protocol |
| Ingestion shapes fixed in the routes and simulator | Adapter interface plus an example third-party format | New integrations without touching the core |
| Channels global | Enabled per hospital, ward or patient | Customers use different tools |
| Nobody could say whether an alert was right | Clinician feedback and false-positive statistics | Evidence for tuning thresholds, without guessing |
| System Health showed made-up gauges and a fixed "100+" audit count | `/metrics`, per-channel success rates, suppression rate, Redis and DB pool figures | Operators see real delivery problems |
| No way to hand the audit trail to a reviewer | Admin CSV/JSON export with filters, a row cap and a log line | Reviews and investigations |

**Upgrade notes.** Install the new requirement (`PyJWT`). Set `JWT_SECRET` and the first Admin. API clients must now authenticate; devices should use `INGEST_API_KEY`.

---

## Known Limitations and Bugs

### Needs a clinical decision

1. **Fractional readings fall between SL1 ranges and score 0.** The table uses whole-number ranges, so for example SpO₂ 91.5%, heart rate 90.5 or temperature 39.05 °C score nothing. The behaviour is preserved by default. On the synthetic dataset, rounding to NEWS2 recording precision before the lookup would change the SL1 sublayer on 281 of 1,000 readings, the final score on 215 and the band on 74, and raise CRITICAL readings from 402 to 435 (each patient scored under their own ID). The ranges can be closed through configuration (`gt`/`lt` bounds).

### Escalation and backend

2. CRITICAL and HIGH dispatch is still awaited inline, so a CRITICAL reading can hold its stream for up to 10 s.
3. Background fall countdowns and EMS retries live in process memory. A crash loses them, and running several instances is untested.
4. Reasoning (LLM) still runs for readings whose escalation is then suppressed, and each suppression adds an audit row.
5. **Booking links may break audit inserts.** The full URL is stored in `appointment_id`, limited to 200 characters.
6. **Claude may often time out.** An 8 s limit is short for a 10,000-token thinking budget.
7. **Empty `.env` values override defaults** for several variables.
8. **Metrics are per process and in memory.** They reset on restart and, with several backend instances, each one reports only its own traffic. There is no database-query latency, tracing or bundled alert rules.
9. **Feedback overwrites.** A second review of the same escalation replaces the first (no history), the free-text note is not screened for identifying details, and the web UI has no feedback screen yet (API only).
8. **The simulator start route defaults to `backend/data/synthetic`,** which does not exist. Set `CSV_DATA_DIR` if the Restart button fails.
9. The "three sustained readings" rule in SL1 has no effect, and `SCORE_MAX_POSSIBLE` is unused.
10. The audit list ignores `offset`.
11. `anthropic`, `sendgrid`, `alembic` and `pydantic-settings` are listed in requirements but appear unused. There is no migration tool.
12. Configuration keeps the latest revision only, not a history of previous values.

### Frontend

13. **The risk score can be stale.** It comes from the newest audit entry (any patient).
14. Score layer breakdown and system gauges are not real measurements. The "Audit Entries" tile shows `100+` whenever any entry exists.
15. Some labels are fixed or outdated, such as "Ward 4B" and a mention of SendGrid.
16. There are no screens for configuration or user management, and controls a role cannot use are still shown (the API refuses them).

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Cannot sign in | Set `SENTINEL_ADMIN_EMAIL` / `SENTINEL_ADMIN_PASSWORD` before the first start; PostgreSQL must be running |
| Signed out after every restart | Set `JWT_SECRET` |
| `403` from the API | The role lacks that permission |
| Browser shows a CORS error | Add the origin to `CORS_ALLOWED_ORIGINS` |
| Expected alert did not send | Look for `SUPPRESSED_COOLDOWN` in the audit log, or a disabled channel |
| Server fails at startup on Redis | Start Redis; remove an empty `REDIS_URL=` line |
| "Database unavailable at startup" | Start PostgreSQL and set `DATABASE_URL` to match docker-compose; remove an empty `DATABASE_URL=` |
| `isolation_forest: not_loaded` | Run the training script |
| Audit Trail is empty | Only HIGH, CRITICAL and fall events are recorded; check PostgreSQL |
| Dashboard shows "Connecting" | Backend not on port 8000, or no audit entry yet |
| Port 3000 URL shows only a placeholder | Open `/preview/sentinel/Dashboard` |
| `pnpm install` or Vite fails on a missing native module | See the platform note under [Frontend](#4-frontend) |
| SMS not delivered | Twilio trial accounts only send to verified numbers |
| SMS or email shows `SKIPPED` | Check contacts, provider credentials and the patient's channel configuration |
| No automatic appointment | Set `CALENDLY_EVENT_TYPE_URI` |
| Nearby search returns 422 | No cached location; start the simulator or pass `lat` and `lng` |

---

## My Contributions

My name: Parth Chauhan | GitHub: [github.com/ParthChauhan1658/SENTINEL-AI](https://github.com/ParthChauhan1658/SENTINEL-AI)

What I built / worked on: Contributed to the original SENTINEL build during Hackanova 5.0 as part of The Three Hackeeters. Independently led the full production-hardening pass afterward: JWT authentication and role-based access control, per-customer configuration (hospital/ward/patient-level thresholds and escalation-channel settings), a pluggable ingestion-adapter layer, alert reliability fixes (cooldown/de-duplication, incident-linked audit trail, zero-alert-channel guard), the SL1 scoring-gap fix, and secrets/repo hygiene cleanup — verified end-to-end against real Redis, PostgreSQL and a browser, not just mocked tests.

---

## Limitations & Disclaimer

- The included dataset is synthetic; the system has not been clinically validated and is not a medical device.
- EMS dispatch uses a mock endpoint by default unless `EMS_API_URL` is configured.
- Escalation thresholds use NEWS2/MEWS-style rules and have not been clinically tuned.
- The dashboard defaults to patient `P01`.

### Future Work

- Validate thresholds with clinical experts and appropriate datasets.
- Integrate and validate an authorized EMS dispatch provider.
- Add deployment, monitoring, and operational security guidance.
- Expand automated integration tests for optional service integrations.

---

## Team

**The Three Hackeeters**

- Parth Chauhan — [github.com/ParthChauhan1658](https://github.com/ParthChauhan1658)
- Pranav Sonmale — [github.com/Sonmale25](https://github.com/Sonmale25)
- Nihar Shah — [github.com/NiharShah10](https://github.com/NiharShah10)

---

## License

Built for Hackanova 5.0. All rights reserved by The Three Hackeeters.

(The `package.json` of the frontend workspace template declares MIT.)
