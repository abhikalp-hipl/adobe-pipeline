import logging
import secrets
import threading
import time
from collections import defaultdict

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.db.database import get_db
from app.db.models import DepartmentCredentials, SuperAdmin
from app.services.auth.app_auth import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)

# Precomputed once so an unknown username still costs one bcrypt verify, the same as
# a known one — otherwise response timing reveals whether a username exists.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))

# Simple in-process per-IP+username login rate limit. Fine for the current
# single-worker deployment; a multi-worker setup would need a shared store
# (e.g. Redis) instead. nginx's own `limit_req` is a good complementary layer
# in front of this, not a replacement for it.
_LOGIN_WINDOW_SECONDS = 60
_LOGIN_MAX_ATTEMPTS_PER_WINDOW = 10
_login_lock = threading.Lock()
_login_attempts: dict[str, list[float]] = defaultdict(list)


def _rate_limited(key: str) -> bool:
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SECONDS
    with _login_lock:
        # Opportunistic prune: drop any key whose attempts are all stale, so this
        # dict doesn't grow for as long as the process lives. attempts[-1] is the
        # most recent one (the list is append-only in increasing time order).
        for stale_key in [k for k, a in _login_attempts.items() if not a or a[-1] <= cutoff]:
            del _login_attempts[stale_key]

        attempts = [t for t in _login_attempts[key] if t > cutoff]
        attempts.append(now)
        _login_attempts[key] = attempts
        return len(attempts) > _LOGIN_MAX_ATTEMPTS_PER_WINDOW


class AppLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class AppLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    department_id: str | None = None


@router.post("/login", response_model=AppLoginResponse)
async def app_login(
    payload: AppLoginRequest, request: Request, db: AsyncSession = Depends(get_db)
) -> AppLoginResponse:
    username = payload.username.strip()
    password = payload.password
    # request.client.host is the TCP peer, not the browser, when nginx sits in front.
    # We deliberately do NOT read X-Forwarded-For ourselves here — an app that trusts
    # a client-supplied header directly can be tricked into rate-limiting the wrong
    # key. Behind nginx, run uvicorn with --proxy-headers --forwarded-allow-ips=<nginx's
    # address> instead: that rewrites request.client to the real client IP, but only
    # when the connecting peer (nginx) is in the trusted list, so request.client.host
    # stays correct here either way. Without that flag (or without nginx forwarding
    # X-Forwarded-For at all) every client shares nginx's address, and one attacker can
    # rate-limit out a shared username for everyone — see the deployment doc.
    client_ip = request.client.host if request.client else "unknown"

    if _rate_limited(f"{client_ip}:{username.lower()}"):
        logger.warning("Login rate limit exceeded: ip=%s username=%s", client_ip, username)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Try again in a minute.",
        )

    super_row = (await db.execute(select(SuperAdmin).where(SuperAdmin.username == username))).scalars().first()
    cred_row = None
    if not super_row:
        cred_row = (
            await db.execute(select(DepartmentCredentials).where(DepartmentCredentials.username == username))
        ).scalars().first()

    # Always run exactly one bcrypt verify, even for an unknown username, so a known
    # username isn't distinguishable from an unknown one by response time.
    stored_hash = (
        super_row.password_hash
        if super_row
        else (cred_row.password_hash if cred_row else _DUMMY_PASSWORD_HASH)
    )
    password_ok = verify_password(password, stored_hash)

    if super_row and password_ok:
        token = create_access_token(username=username, role="super_admin", department_id=None)
        return AppLoginResponse(access_token=token, role="super_admin", department_id=None)

    if cred_row and password_ok:
        token = create_access_token(
            username=username,
            role="dept_user",
            department_id=cred_row.department_id,
        )
        return AppLoginResponse(access_token=token, role="dept_user", department_id=cred_row.department_id)

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
