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
