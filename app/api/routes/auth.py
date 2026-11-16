import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.db.database import get_db
from app.db.models import Department
from app.services.auth.app_auth import CurrentUser, require_dept_user, require_super_admin
from app.services.auth.microsoft_auth import MicrosoftAuthError, MicrosoftAuthService
from app.services.storage.onedrive import ensure_pipeline_folders

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)

OAUTH_ORIGIN_ADMIN = "admin"
OAUTH_ORIGIN_DASHBOARD = "dashboard"

_DASHBOARD_CLOSE_PAGE = """<!doctype html>
<html lang=\"en\">
  <head>
    <meta charset=\"utf-8\" />
    <title>Microsoft sign-in complete</title>
    <style>
      body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
             background: #0f172a; color: #f1f5f9; display: flex; align-items: center;
             justify-content: center; height: 100vh; margin: 0; }
      .card { background: #1e293b; padding: 32px 36px; border-radius: 16px;
              border: 1px solid #334155; max-width: 360px; text-align: center;
              box-shadow: 0 10px 30px rgba(0,0,0,0.35); }
      h1 { font-size: 18px; margin: 0 0 8px; font-weight: 600; }
      p { font-size: 13px; color: #cbd5e1; margin: 0; line-height: 1.5; }
    </style>
  </head>
  <body>
    <div class=\"card\">
      <h1>Microsoft sign-in complete</h1>
      <p>You can close this window and return to the dashboard.</p>
    </div>
    <script>
      try { window.close(); } catch (e) {}
    </script>
  </body>
</html>
"""


class MicrosoftLoginUrlResponse(BaseModel):
    redirect_url: str


def _set_oauth_cookies(response: Response, *, state: str, department_id: str, origin: str) -> None:
    response.set_cookie(
        key="ms_oauth_state",
        value=state,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        max_age=600,
    )
    response.set_cookie(
        key="ms_oauth_department_id",
        value=department_id,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        max_age=600,
    )
    response.set_cookie(
        key="ms_oauth_origin",
        value=origin,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        max_age=600,
    )


def _prepare_dept_oauth(department: Department) -> tuple[str, str]:
    auth_service = MicrosoftAuthService()
    state = auth_service.generate_state()
    login_hint = (department.admin_email or "").strip() or None
    # Do not silently reuse the browser's Microsoft session for the wrong account (see settings.MS_DEPT_OAUTH_PROMPT).
    dept_auth_url = auth_service.build_login_url(
        state=state,
        prompt=settings.MS_DEPT_OAUTH_PROMPT,
        login_hint=login_hint,
    )
    return state, dept_auth_url


@router.get("/dept/{department_id}/login", response_model=MicrosoftLoginUrlResponse)
async def department_microsoft_login(
    department_id: str,
    response: Response,
    admin: Annotated[CurrentUser, Depends(require_super_admin)],
    db: AsyncSession = Depends(get_db),
) -> MicrosoftLoginUrlResponse:
    """Begin Microsoft OAuth for a department, from the admin panel.

    Requires a super admin session. Previously this was a bare, unauthenticated
    redirect: anyone who knew or guessed a department UUID could start the flow
    and bind their own Microsoft account to that department. It now returns the
    Microsoft authorize URL as JSON (same shape as /me/microsoft/login) so the
    frontend calls it with its Bearer token first, then opens the returned URL.
    """
    dept = (await db.execute(select(Department).where(Department.id == department_id))).scalars().first()
    if not dept:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department not found.")
    state, dept_auth_url = _prepare_dept_oauth(dept)
    _set_oauth_cookies(response, state=state, department_id=dept.id, origin=OAUTH_ORIGIN_ADMIN)
    return MicrosoftLoginUrlResponse(redirect_url=dept_auth_url)


@router.get("/me/microsoft/login", response_model=MicrosoftLoginUrlResponse)
async def department_microsoft_login_me(
    response: Response,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MicrosoftLoginUrlResponse:
    """Begin Microsoft OAuth for the current dept user.

    Returns the Microsoft authorize URL and sets the state/department/origin
    cookies on the response so that the OAuth callback can verify them when the
    browser is navigated to the returned URL (in a popup).
    """
    assert user.department_id
    dept = (
        (await db.execute(select(Department).where(Department.id == user.department_id)))
        .scalars()
        .first()
    )
    if not dept:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department not found.")
    state, dept_auth_url = _prepare_dept_oauth(dept)
    _set_oauth_cookies(response, state=state, department_id=dept.id, origin=OAUTH_ORIGIN_DASHBOARD)
    return MicrosoftLoginUrlResponse(redirect_url=dept_auth_url)


@router.get("/callback")
async def microsoft_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> Response:
    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Microsoft authorization failed: {error} {error_description}".strip(),
        )
    if not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Authorization code is missing.")
    expected_state = request.cookies.get("ms_oauth_state", "")
    if not state or not expected_state or state != expected_state:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OAuth state.")

    dept_id = request.cookies.get("ms_oauth_department_id", "").strip()
    origin = request.cookies.get("ms_oauth_origin", "").strip() or OAUTH_ORIGIN_ADMIN

    auth_service = MicrosoftAuthService()
    try:
        token_payload = await auth_service.exchange_code_for_tokens(code=code)
        if not dept_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Department context missing. Start Microsoft sign-in from the admin panel.",
            )
        await auth_service.save_tokens_for_department(db=db, department_id=dept_id, payload=token_payload)
        dept = (
            (
                await db.execute(
                    select(Department)
                    .where(Department.id == dept_id)
                    .options(selectinload(Department.config))
                )
            )
            .scalars()
            .first()
        )
        cfg = dept.config if dept else None
        await ensure_pipeline_folders(
            token_payload.access_token,
            intake_folder=cfg.intake_folder if cfg else None,
            processed_folder=cfg.processed_folder if cfg else None,
            output_success_folder=cfg.output_success_folder if cfg else None,
            output_failure_folder=cfg.output_failure_folder if cfg else None,
        )
        logger.info(
            "Microsoft dept OAuth success: department_id=%s tenant_id=%s user_email=%s origin=%s",
            dept_id,
            token_payload.tenant_id,
            token_payload.user_email,
            origin,
        )
    except MicrosoftAuthError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if origin == OAUTH_ORIGIN_DASHBOARD:
        response: Response = HTMLResponse(content=_DASHBOARD_CLOSE_PAGE, status_code=status.HTTP_200_OK)
    else:
        admin_url = settings.FRONTEND_ADMIN_URL.rstrip("/")
        redirect_url = (
            f"{admin_url}&dept_oauth=success"
            if "?" in admin_url
            else f"{admin_url}?dept_oauth=success"
        )
        response = RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)
    response.delete_cookie("ms_oauth_state")
    response.delete_cookie("ms_oauth_department_id")
    response.delete_cookie("ms_oauth_origin")
    return response


