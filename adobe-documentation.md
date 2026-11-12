# Adobe PDF Processing

Multi-department PDF accessibility pipeline using Adobe PDF Services, Microsoft OneDrive, and a React dashboard.

## Overview

Departments place PDF/DOC/DOCX files in a OneDrive intake folder. A background scheduler downloads them, runs Adobe convert → precheck → auto-tag → accessibility check, then writes tagged PDFs and reports back to OneDrive. Operators use a FastAPI backend and React UI to manage departments, monitor runs, inspect accessibility findings, and send SMTP notifications.

## Features

- Per-department OneDrive intake/processed/output folders via Microsoft Graph
- Adobe PDF Services pipeline (convert, auto-tag, accessibility check)
- Background scheduler with configurable intervals and on-demand runs
- Super-admin and department-user JWT auth
- Live pipeline status over SSE
- Run history and page-level accessibility report viewing
- SMTP email summaries for pipeline and end-of-day reports

## Tech Stack

| Layer | Stack |
|-------|--------|
| Backend | Python, FastAPI, Uvicorn, SQLAlchemy 2 (async), Pydantic |
| Database | SQLite (`aiosqlite`, `documents.db`) |
| Frontend | React 18, Vite 7, Tailwind CSS, Axios, MUI (date/time pickers) |
| Integrations | Adobe PDF Services SDK, Microsoft Graph / OAuth, SMTP (`aiosmtplib`) |
| PDF tooling | PyPDF2, pikepdf, openpyxl |

## Requirements

- Python 3.11+ (project venv uses 3.11.8)
- Node.js 18+ and npm (for the frontend)
- Adobe PDF Services credentials
- Microsoft Entra app registration (client ID, secret, tenant) with OneDrive/Graph access
- SMTP server (for email notifications)
- `STORAGE_PROVIDER` must be `onedrive` (enforced at startup)

## Setup / Installation

```bash
# Backend
python -m venv env
# Windows:
env\Scripts\activate
# macOS/Linux:
# source env/bin/activate
pip install -r requirements.txt

# Configure root .env (see Environment Variables)
# Copy values into a new .env file in the project root

# Frontend
cd frontend
npm install
# Optional: create frontend/.env with VITE_API_BASE if API is not on localhost:8000
```

## Project Structure

```
.
├── app/                 # FastAPI backend
│   ├── api/routes/      # HTTP routers (auth, admin, files, scheduler, runs, …)
│   ├── core/            # Settings / env loading
│   ├── db/              # SQLAlchemy models and engine
│   ├── schemas/         # Pydantic schemas
│   └── services/        # Adobe, OneDrive, scheduler, orchestrator, email, auth
├── frontend/            # React + Vite dashboard
├── requirements.txt     # Python dependencies
├── documents.db         # SQLite DB (created at runtime)
└── .env                 # Backend secrets (not committed)
```

## Usage

From the project root (with the venv active and `.env` configured):

```bash
# API — http://localhost:8000  (docs at /docs)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Frontend — http://localhost:5173
cd frontend
npm run dev
```

1. Open `http://localhost:5173/login`.
2. Sign in as super admin (defaults: `admin` / `changeme`, or values from `SUPER_ADMIN_*`).
3. Create a department in `/admin`, then connect Microsoft OAuth for that department.
4. Sign in as the department user, confirm OneDrive folders under `AdobePipeline/`, and place files in `intake`.
5. Wait for the scheduler interval or trigger a run from the dashboard.


## Environment Variables

### Backend (`.env` in project root)

| Name | Description | Required |
|------|-------------|----------|
| `ADOBE_CLIENT_ID` | Adobe PDF Services client ID (alias: `PDF_SERVICES_CLIENT_ID`) | Yes (for processing) |
| `ADOBE_CLIENT_SECRET` | Adobe PDF Services client secret (alias: `PDF_SERVICES_CLIENT_SECRET`) | Yes (for processing) |
| `STORAGE_PROVIDER` | Must be `onedrive` | Yes |
| `MS_CLIENT_ID` | Microsoft Entra application client ID | Yes (for OneDrive) |
| `MS_CLIENT_SECRET` | Microsoft Entra client secret | Yes (for OneDrive) |
| `MS_TENANT_ID` | Microsoft tenant ID | Yes (for OneDrive) |
| `MS_REDIRECT_URI` | OAuth callback URL (default `http://localhost:8000/auth/callback`) | Optional |
| `MS_DEPT_OAUTH_PROMPT` | OAuth prompt mode (default `select_account`) | Optional |
| `FRONTEND_DASHBOARD_URL` | Post-OAuth dashboard redirect (default `http://localhost:5173/dashboard`) | Optional |
| `FRONTEND_ADMIN_URL` | Post-OAuth admin redirect (default `http://localhost:5173/admin`) | Optional |
| `JWT_SECRET` | Secret for app JWTs | Yes (change from default) |
| `JWT_EXPIRE_MINUTES` | JWT lifetime in minutes (default `1440`) | Optional |
| `SUPER_ADMIN_USERNAME` | Bootstrap super-admin username (default `admin`) | Optional |
| `SUPER_ADMIN_PASSWORD` | Bootstrap super-admin password (default `changeme`) | Optional |
| `SMTP_HOST` | SMTP host | Yes (for email) |
| `SMTP_PORT` | SMTP port | Yes (for email) |
| `SMTP_USER` | SMTP username | Yes (for email) |
| `SMTP_PASSWORD` | SMTP password | Yes (for email) |
| `EMAIL_FROM` | From address for outbound mail | Yes (for email) |
| `SMTP_USE_SSL` | Use SSL instead of STARTTLS (`true`/`false`) | Optional |
| `SMTP_TLS_CA_FILE` | Custom CA file for SMTP TLS | Optional |
| `SMTP_TLS_INSECURE` | Disable SMTP TLS cert verification | Optional |
| `SCHEDULER_INTERVAL_SECONDS` | Default poll interval (default `300`) | Optional |
| `MAX_FILES_PER_CYCLE` | Files processed per cycle (default `2`) | Optional |
| `MAX_CYCLES_PER_RUN` | Max cycles per scheduled run (default `20`) | Optional |
| `PROCESSING_DELAY_SECONDS` | Delay between files (default `5`) | Optional |
| `MAX_PDF_SIZE_MB` | Max PDF size in MB (default `100`) | Optional |

### Frontend (`frontend/.env`)

| Name | Description | Required |
|------|-------------|----------|
| `VITE_API_BASE` | Backend base URL (default `http://localhost:8000`) | Optional |
