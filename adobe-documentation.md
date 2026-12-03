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
# API — http://localhost:8000  (interactive docs at /docs only if ENABLE_DOCS=true; off by default)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Frontend — http://localhost:5173
cd frontend
npm run dev
```

1. Open `http://localhost:5173/login`.
2. Sign in as super admin — username defaults to `admin` (`SUPER_ADMIN_USERNAME`);
   there is no default password, it must be set via `SUPER_ADMIN_PASSWORD`.
3. Create a department in `/admin`.

The rest depends on `STORAGE_BACKEND`:

**OneDrive mode** (`STORAGE_BACKEND=onedrive`, the default):

4. From `/admin`, connect Microsoft OAuth for the department.
5. Sign in as the department user, confirm OneDrive folders under `AdobePipeline/`, and place files in `intake`.
6. Wait for the scheduler interval or trigger a run from the dashboard.

**Server mode** (`STORAGE_BACKEND=server`, see
[Production / server deployment](#production--server-deployment) for the
full `STORAGE_ROOT`/SFTP setup):

4. Sign in as the department user — there's no Microsoft "Connect" step; the
   admin panel and dashboard hide all of that UI in this mode.
5. Either click "Upload" in the dashboard and choose a file, or have it
   dropped into `STORAGE_ROOT/<department_id>/<intake_folder>` over SFTP.
6. Wait for `INTAKE_STABLE_SECONDS` plus the scheduler interval, or trigger
   a run from the dashboard once the file has stopped changing.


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
| `APP_TIMEZONE` | IANA timezone name (e.g. `America/New_York`) used for the daily end-of-day report's `eod_time` comparison and last-sent-date tracking (default `Asia/Kolkata`) | Optional |
| `ENV_FILE` | Absolute path to the `.env` file, if not the project root | Optional |

### Frontend (`frontend/.env`)

| Name | Description | Required |
|------|-------------|----------|
| `VITE_API_BASE` | Backend base URL, read only at build time (default `http://localhost:8000`) | Optional |


## Production / server deployment

Linux, systemd and nginx. No Docker/container setup is covered here.

### Backend: systemd service

Create a dedicated, non-login service user and a project directory it owns:

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin pdftool
mkdir -p /opt/pdf-tool /var/lib/pdf-tool/storage /var/lib/pdf-tool/db
chown -R pdftool:pdftool /opt/pdf-tool /var/lib/pdf-tool
```

Clone the repo into `/opt/pdf-tool`, create a venv, `pip install -r
requirements.txt`, and write `.env` (mode `600`, owned by `pdftool`) with the
production values from [Environment Variables](#environment-variables) —
`STORAGE_ROOT=/var/lib/pdf-tool/storage` and `DATABASE_URL` (or just the
working directory) under `/var/lib/pdf-tool/db` if you want the database off
the code directory.

`/etc/systemd/system/pdf-tool.service`:

```ini
[Unit]
Description=Adobe PDF Processing backend
After=network.target

[Service]
Type=simple
User=pdftool
Group=pdftool
WorkingDirectory=/opt/pdf-tool
EnvironmentFile=/opt/pdf-tool/.env
ExecStart=/opt/pdf-tool/env/bin/uvicorn app.main:app \
    --host 127.0.0.1 --port 8000 \
    --proxy-headers --forwarded-allow-ips=127.0.0.1 \
    --no-access-log
Restart=on-failure
RestartSec=5

# Hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/pdf-tool /var/lib/pdf-tool/storage /var/lib/pdf-tool/db

[Install]
WantedBy=multi-user.target
```

Notes:

- **`EnvironmentFile=`** points at an absolute path, same spirit as the
  app's own `ENV_FILE` (see [Environment Variables](#environment-variables)):
  neither should depend on whatever directory systemd happens to run from.
  Values systemd loads this way are already in the process environment
  before Python starts, so `python-dotenv`'s own `.env` load (which never
  overrides an existing environment variable) just confirms them.
- **Single worker, no `--workers N`.** The scheduler that polls
  intake/OneDrive and runs the pipeline lives in-process and keeps its state
  in memory (which department is currently running, SSE subscribers, the
  per-department interval clock). A second worker process would be a second,
  independent scheduler with no knowledge of the first, so every department
  would be polled and processed twice, outputs would race each other, and
  SSE clients connected to one worker would never see events published by
  the other. Horizontal scaling would need the scheduler pulled out into its
  own process with a shared store (e.g. Redis-backed locks/pub-sub) — not
  something to reach for without a real need.
- **`--proxy-headers --forwarded-allow-ips=127.0.0.1`** is required for the
  login rate limiter (and anything else keyed on client IP) to see real
  visitor IPs instead of nginx's — see
  [Reverse proxy and client IPs](#reverse-proxy-and-client-ips).
- **`--no-access-log`** turns off uvicorn's own access log, which (unlike
  nginx's, configured below) logs the full request line including the query
  string — and the SSE endpoint's JWT travels as `?token=...`. nginx's access
  log is the one that should record requests here.
- **`ReadWritePaths`** must list every directory the process writes to:
  the project directory (for the SQLite file, if it lives there) and
  `STORAGE_ROOT` and the database directory if you moved them out from under
  `/opt/pdf-tool`. `ProtectSystem=strict` makes everything else on the
  filesystem read-only to this service, including `/opt/pdf-tool` itself
  unless listed.
- Enable and start it with `systemctl enable --now pdf-tool`, and check
  `journalctl -u pdf-tool -f` for the startup log (including any
  `validate_settings()` failure).

### nginx

```nginx
# Logs the path only, never the query string — the SSE endpoint's JWT is a
# query parameter (see the systemd --no-access-log note above).
log_format pdftool '$remote_addr - [$time_local] "$request_method $uri $server_protocol" '
                    '$status $body_bytes_sent "$http_referer" "$http_user_agent"';

server {
    listen 80;
    server_name pdf-tool.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name pdf-tool.example.com;

    ssl_certificate     /etc/ssl/pdf-tool/fullchain.pem;
    ssl_certificate_key /etc/ssl/pdf-tool/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;

    access_log /var/log/nginx/pdf-tool.access.log pdftool;

    # MAX_UPLOAD_MB (see Environment Variables) plus ~10% margin for multipart
    # overhead. Keep this in sync with MAX_UPLOAD_MB — nginx enforces whichever
    # limit is smaller, so a mismatch here just produces a confusing 413.
    client_max_body_size 110m;

    root /var/www/pdf-tool/dist;
    location / {
        try_files $uri /index.html;
    }

    # SSE: buffering off (or events arrive in bursts, not live) and a long
    # read timeout (the connection is meant to stay open).
    location /scheduler/events {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }

    # Every other API path. Check GET /docs (with ENABLE_DOCS=true) against
    # this list if you add routes later.
    location ~ ^/(auth|admin|departments|files|file-content|file-preview-pdf|runs|scheduler|accessibility|settings|email-group|health|config|docs|openapi\.json) {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # Generous enough for a large upload/download; MAX_UPLOAD_MB caps the body
        # size separately above.
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
    }
}
```

`nginx -t && systemctl reload nginx` after any change.

### Frontend: build and serve

```bash
cd frontend
npm ci
VITE_API_BASE=https://pdf-tool.example.com npm run build
cp -r dist/* /var/www/pdf-tool/dist/
```

`VITE_API_BASE` (documented in [`frontend/.env.example`](frontend/.env.example))
is read only at build time — Vite inlines it into the built JS, so changing
it on the server afterwards does nothing. Rebuild and re-copy `dist`
whenever it changes. With nginx serving `dist` and proxying the API paths on
the same hostname (as above), the frontend and API share one origin, so
`CORS_ORIGINS` can stay empty.

### Backups and disk space

- **Database**: back up the SQLite file regularly — it's safe to do this
  while the app is running:
  ```bash
  sqlite3 /var/lib/pdf-tool/db/documents.db ".backup /backups/documents-$(date +%F).db"
  ```
  Keep a rolling window of backups and copy them off-host.
- **`STORAGE_ROOT`** (server mode only): back up the whole tree — it holds
  every department's intake, processed, and output files. An `rsync` or
  `tar` job on the same schedule as the database backup keeps the two
  reasonably consistent for a restore.
- **Disk space**: each processed file produces roughly two to three output
  files (tagged PDF, accessibility report JSON, and an xlsx report)
  alongside the original, so budget storage accordingly and monitor free
  space on whatever volume holds `STORAGE_ROOT` and the database (host-level
  monitoring, or a simple cron check against `df`).
- **Log rotation**: nginx's logs rotate via the distribution's own
  `logrotate` config already (check `/etc/logrotate.d/nginx`). The backend's
  logs go to the systemd journal — control their retention with
  `SystemMaxUse=`/`MaxRetentionSec=` in `/etc/systemd/journald.conf`, or add
  a `logrotate` entry if you redirect stdout/stderr to a file instead.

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

### Known risks

Not fixed in this pass — accepted for now, or needing a change too large for
a minimal diff:

- **`xlsx` 0.18.5 (prototype pollution, ReDoS).** Browser-side only: it
  triggers when a department user opens a planted `.xlsx` sitting in a
  folder someone else can write to (SFTP in server mode, or direct OneDrive
  folder access in onedrive mode) — not a server-side or pre-auth exploit.
  npm has no fixed version of this package; the remedy is swapping to
  SheetJS's own fixed build (distributed outside npm) or another library,
  not something to patch in place.
- **The SSE JWT in the query string** (`/scheduler/events?token=...`). The
  nginx `log_format` and uvicorn's `--no-access-log` above keep it out of
  this stack's own logs, but it's still visible in the URL to any other
  proxy, browser extension, or tool sitting in the request path.
- **Microsoft tokens stored in plaintext in the database** (onedrive mode).
  Anyone who can read `documents.db` (or wherever `DATABASE_URL` points) can
  read every department's Microsoft access and refresh tokens. Encrypting
  these at rest (e.g. a Fernet key from a new env var) is a real fix, not
  done here.
- **A deleted department's existing JWTs stay valid** until they naturally
  expire (see `JWT_EXPIRE_MINUTES`) — deleting a department only makes its
  API calls start 404ing, it doesn't revoke tokens already issued.
- **Dependency notes**: `requests` is held at `~=2.32.3` because
  `pdfservices-sdk` 4.2.0 requires it, not because this codebase calls it
  directly. `pypdf`'s one remaining advisory (as of the versions pinned in
  `requirements.txt`) affects only direct calls to `extract_zipped_paths`,
  which nothing in this codebase calls (checked: no matches anywhere in the
  repo).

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
- Open the browser's Network tab, connect to `/scheduler/events` (SSE), and
  confirm the request URL still carries the JWT as `?token=...` — this is a
  known, not-yet-fixed issue: that token reaches any access log that records
  full request lines. The systemd unit's `--no-access-log` and nginx's
  `$uri`-only `log_format` (see [nginx](#nginx)) exist specifically to keep
  it out of *this* deployment's own logs, but the token itself is still
  exposed in the URL to anything else that can see the request (browser
  history, any other proxy in the path, etc.).

#### Passwords, email headers, and error detail

- Try creating or changing a department password under 10 characters →
  rejected. Leaving the password field blank on an edit → the existing
  password is kept, with no length error (it's not re-validated).
- Set `SMTP_TLS_INSECURE=true` and start the backend → a prominent, hard-to-miss
  warning appears in the startup log (`journalctl -u pdf-tool`), not just a
  single `WARNING` line buried among normal startup output.
- Create (or rename, if your SMTP/email flow allows it) a department with a
  name containing a newline or carriage return — if your tooling allows
  entering one, otherwise edit the row directly in the database for this one
  test. Trigger a pipeline email for it and confirm the email has no extra
  headers and arrives as a normal single-recipient message (no injected
  `Bcc` or similar) rather than erroring or misbehaving.
- Force a pipeline failure whose root cause isn't a recognized Adobe error
  code (e.g. delete the intake file out from under the scheduler mid-run) →
  the run's `error` field returned by `GET /runs/{id}/files` is a generic
  message with no filesystem path in it, while the backend log
  (`Pipeline failure details: ...`) has the full detail including the path.
