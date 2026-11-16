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
2. Sign in as super admin — username defaults to `admin` (`SUPER_ADMIN_USERNAME`);
   there is no default password, it must be set via `SUPER_ADMIN_PASSWORD`.
3. Create a department in `/admin`, then connect Microsoft OAuth for that department.
4. Sign in as the department user, confirm OneDrive folders under `AdobePipeline/`, and place files in `intake`.
5. Wait for the scheduler interval or trigger a run from the dashboard.


## Environment Variables

### Backend (`.env` in project root)

| Name | Description | Required |
|------|-------------|----------|
| `JWT_SECRET` | Secret for app JWTs — at least 32 random characters, no default | Yes |
| `JWT_EXPIRE_MINUTES` | JWT lifetime in minutes (default `480`) | Optional |
| `SUPER_ADMIN_USERNAME` | Bootstrap super-admin username (default `admin`) | Optional |
| `SUPER_ADMIN_PASSWORD` | Bootstrap super-admin password — no default, used only to create the first super admin on an empty database | Yes, the first time |
| `CORS_ORIGINS` | Comma-separated browser origins allowed cross-origin; leave empty when nginx serves frontend+API from one origin | Optional |
| `ENABLE_DOCS` | Enable `/docs`, `/redoc`, `/openapi.json` (default `false`) | Optional |
| `COOKIE_SECURE` | `Secure` flag on the OAuth cookies (default `true`; `false` only for plain-http local dev) | Optional |
| `STORAGE_BACKEND` | `onedrive` (default) or `server`. `STORAGE_PROVIDER` is accepted as an alias for one release | Optional |
| `STORAGE_ROOT` | Absolute path for local-filesystem storage | Yes, if `STORAGE_BACKEND=server` |
| `INTAKE_STABLE_SECONDS` | Seconds an intake file's size/mtime must be unchanged before it's processed (default `10`) | Optional |
| `MAX_UPLOAD_MB` | Browser-upload size limit, server mode only (default `100`) | Optional |
| `MS_CLIENT_ID` | Microsoft Entra application client ID | Yes, if `STORAGE_BACKEND=onedrive` |
| `MS_CLIENT_SECRET` | Microsoft Entra client secret | Yes, if `STORAGE_BACKEND=onedrive` |
| `MS_REDIRECT_URI` | OAuth callback URL (default `http://localhost:8000/auth/callback`) | Optional |
| `MS_DEPT_OAUTH_PROMPT` | OAuth prompt mode (default `select_account`) | Optional |
| `FRONTEND_DASHBOARD_URL` | Post-OAuth dashboard redirect, also the link used in emails (default `http://localhost:5173/dashboard`) | Optional |
| `FRONTEND_ADMIN_URL` | Post-OAuth admin redirect (default `http://localhost:5173/admin`) | Optional |
| `ADOBE_CLIENT_ID` | Adobe PDF Services client ID (alias: `PDF_SERVICES_CLIENT_ID`) | Yes |
| `ADOBE_CLIENT_SECRET` | Adobe PDF Services client secret (alias: `PDF_SERVICES_CLIENT_SECRET`) | Yes |
| `SMTP_HOST` | SMTP host | Yes |
| `SMTP_PORT` | SMTP port | Yes |
| `SMTP_USER` | SMTP username | Yes |
| `SMTP_PASSWORD` | SMTP password | Yes |
| `EMAIL_FROM` | From address for outbound mail | Yes |
| `SMTP_USE_SSL` | Use SSL instead of STARTTLS (`true`/`false`) | Optional |
| `SMTP_TLS_CA_FILE` | Custom CA file for SMTP TLS | Optional |
| `SMTP_TLS_INSECURE` | Disable SMTP TLS cert verification — never enable in production | Optional |
| `SCHEDULER_INTERVAL_SECONDS` | Default poll interval (default `300`) | Optional |
| `MAX_FILES_PER_CYCLE` | Files processed per cycle (default `2`) | Optional |
| `MAX_CYCLES_PER_RUN` | Max cycles per scheduled run (default `20`) | Optional |
| `PROCESSING_DELAY_SECONDS` | Delay between files (default `5`) | Optional |
| `MAX_PDF_SIZE_MB` | Max PDF size in MB (default `100`) | Optional |
| `LOG_LEVEL` | Root log level, e.g. `INFO`, `WARNING`, `DEBUG` (default `INFO`) | Optional |
| `ENV_FILE` | Absolute path to the `.env` file, if not the project root | Optional |

### Frontend (`frontend/.env`)

| Name | Description | Required |
|------|-------------|----------|
| `VITE_API_BASE` | Backend base URL, read only at build time (default `http://localhost:8000`) | Optional |


## Production / server deployment

### Reverse proxy and client IPs

The login rate limiter (`POST /auth/login`) and anything else that keys on the
caller's IP read it from `request.client.host`, never from an `X-Forwarded-For`
header directly — the app does not trust that header on its own, since a client
can set it to anything. Behind nginx (or any reverse proxy), two things both
need to be true for `request.client.host` to actually be the visitor's IP
instead of the proxy's:

1. **nginx forwards it**: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
   in the `location` block that proxies to uvicorn.
2. **uvicorn is told to trust nginx and rewrite the client from it**:
   ```bash
   uvicorn app.main:app --host 127.0.0.1 --port 8000 \
     --proxy-headers --forwarded-allow-ips=127.0.0.1
   ```
   `--forwarded-allow-ips` should be nginx's address (`127.0.0.1` when nginx
   and uvicorn run on the same host) — uvicorn only honors `X-Forwarded-For`
   from a connection that already comes from a trusted address, so a client
   can't spoof its own IP by sending that header straight to uvicorn.

Without both, every request looks like it comes from nginx's own address, and
the per-IP part of the login rate limit effectively becomes a single shared
bucket — one attacker hammering a known username can lock out every real user
behind that nginx for a minute at a time.

### SFTP intake access (server storage mode)

When `STORAGE_BACKEND=server`, a department's intake folder lives at
`STORAGE_ROOT/<department_id>/<intake_folder>` and is created group-writable
with the setgid bit (`chmod 2770`), so files an SFTP user drops there are
readable and movable by the service user running the app, without that SFTP
user needing access to the department's other folders (`processed`,
`output/success`, `output/failure`, or any other department's intake folder).

To wire this up:

1. **Create a shared group** that both the service user and the SFTP user
   belong to, e.g.:
   ```bash
   groupadd pdftool-intake
   usermod -aG pdftool-intake <service-user>
   usermod -aG pdftool-intake <sftp-user>
   ```
2. **Set the group on each department's intake folder** (the app sets the
   permission bits, but not the group — it doesn't know which group you
   chose):
   ```bash
   chgrp -R pdftool-intake STORAGE_ROOT/<department_id>/<intake_folder>
   ```
   Repeat per department, or run it after every new department is created.
   Because the intake folder is setgid, new files the SFTP user creates
   inside it inherit this group automatically.
3. **Restrict the SFTP user to intake-only access.** With OpenSSH's
   `internal-sftp`, chroot the SFTP user to the department's intake folder
   (or a path tree that only exposes it) in `sshd_config`:
   ```
   Match User <sftp-user>
       ChrootDirectory STORAGE_ROOT/<department_id>
       ForceCommand internal-sftp -u 0007
       AllowTcpForwarding no
       X11Forwarding no
   ```
   `-u 0007` sets the SFTP session's umask so uploaded files are at least
   group-readable/writable (mode `0660`) — without it, a restrictive default
   umask (e.g. `0077`) can leave files the service user can't read or move,
   even though the directory itself is group-writable. The chroot also keeps
   the SFTP user out of `processed`/`output/*` and every other department's
   folders, which plain Unix permissions alone wouldn't guarantee once the
   user can see the parent `STORAGE_ROOT/<department_id>` directory.
4. **Verify**: as the SFTP user, upload a file into the intake folder; as the
   service user (or `sudo -u <service-user>`), confirm you can read and move
   it. If not, check the file's owning group (`ls -l`) against the service
   user's groups (`id <service-user>`).

### Server test checklist

#### Configuration

- Start with `STORAGE_BACKEND=onedrive` and no `JWT_SECRET` set → startup
  fails with a clear error.
- Start with a `JWT_SECRET` under 32 characters → startup fails.
- Start with `SUPER_ADMIN_PASSWORD` unset or `changeme` on a fresh database →
  startup fails.
- `ENABLE_DOCS` unset → `GET /docs` returns 404. `ENABLE_DOCS=true` → it
  returns the Swagger UI.
- Log in as the super admin on a fresh database and confirm no
  `default_dept` / `changeme` department login exists.

#### OneDrive mode

- With `STORAGE_BACKEND=onedrive`, confirm file listing, intake processing,
  and output upload behave exactly as before — no visible change from the
  server-mode work.
- From the admin panel, click "Connect" for a department: confirm the
  Microsoft sign-in popup opens only after the authenticated API call
  succeeds (Network tab shows `GET /auth/dept/<id>/login` returning JSON,
  not a redirect).
- Attempt to open `GET /auth/dept/<id>/login` directly in a browser while
  logged out (or logged in as a department user, not a super admin) →
  expect 401/403, not a Microsoft redirect.
- Repeatedly submit the wrong password for the same username → after the
  configured limit, the login endpoint returns 429 for roughly a minute.

#### Server mode

- `STORAGE_ROOT` unset, relative, or pointing at a non-writable path → each
  fails startup with a clear message.
- With a valid `STORAGE_ROOT`, confirm `STORAGE_ROOT/<department_id>/intake`
  has the setgid bit and group-write (`ls -ld` shows `...rws` and the sticky
  group bit), and that `processed`/`output/success`/`output/failure` are
  `0750`.
- The "Microsoft" column, "Connect" button, and "(Microsoft)" labels are
  absent from the admin panel and department settings.
- Logging in as a department user goes straight to the dashboard — no
  Microsoft reconnect screen.
- Drop a file into the intake folder (via SFTP or direct copy); confirm it
  is *not* picked up until `INTAKE_STABLE_SECONDS` after the last write (the
  backend log shows "Local intake batch prepared").
- Drop the identical file again (same name, size, and modified time) after
  it's processed → it's skipped as a duplicate. Change its size or content
  and drop it again → it's reprocessed.
- Confirm a processed file never overwrites another in `processed` or
  `output/*` — a repeated name gets a numeric suffix instead.
- Force a pipeline failure (e.g. a corrupt PDF) and confirm the original
  lands in `output/failure`, not silently dropped.
- Try a crafted or path-traversal file id against `/file-content` → expect
  404, not an error or a leaked path.
- `GET /departments/me/microsoft-status` returns `connected: true`.
- Any `/auth/*` Microsoft OAuth route returns 404 (the router isn't
  mounted).
- Requesting a DOC/DOCX preview returns a clean 400 "not available", not a
  500 or 502.
- Request a file whose stored type is HTML or SVG (e.g. one placed directly
  via SFTP, bypassing the upload endpoint's extension check) through
  `GET /file-content` → confirm the response is `Content-Disposition:
  attachment` (downloads instead of rendering), and the response includes
  `X-Content-Type-Options: nosniff`.

#### Upload and sessions

- `GET /config` needs no `Authorization` header and returns
  `storage_backend`, `max_upload_mb`, and `allowed_upload_extensions` — no
  secrets.
- In server mode, log in as a department user, click "Upload", and choose a
  valid PDF → it appears in the intake folder and is processed on the next
  run.
- Upload a `.pdf` that is actually a renamed `.txt` (bad magic bytes) →
  expect 400 "does not look like a valid PDF".
- Upload a disallowed extension (e.g. `.exe`) → expect 400 "unsupported file
  type".
- Upload a file larger than `MAX_UPLOAD_MB` → expect 413, and confirm no
  partial file is left in the intake folder afterwards.
- Upload the same filename twice → the second upload lands under a
  suffixed name, not overwriting the first.
- In OneDrive mode, `POST /files/upload` returns 400 ("only available when
  `STORAGE_BACKEND=server`") rather than being hidden entirely.
- Let a session JWT expire (or edit it to be invalid) and make any request
  → the browser is redirected to `/login` and the stored token is cleared,
  instead of showing a stale Microsoft-reconnect screen.
- A wrong-password login attempt does *not* trigger that redirect — the
  login form just shows an error.
- "Log out" from the profile menu works in both modes.
