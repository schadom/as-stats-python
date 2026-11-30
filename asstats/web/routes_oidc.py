"""Single sign-on with OpenID Connect, next to the local accounts.

The first login creates a read-only account; administrators change its role in the UI.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Config, get_config
from ..models import ROLE_READONLY, User
from . import oidc
from .deps import get_db
from .routes_auth import open_session

log = logging.getLogger(__name__)
router = APIRouter()

FLOW_COOKIE = "asstats_oidc"
FLOW_PATH = "/api/auth/oidc"
FLOW_TTL = 600
USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
ERROR_CODE_RE = re.compile(r"^[a-z_]{1,64}$")


def _enabled() -> Config:
    cfg = get_config()
    if not cfg.oidc_enabled:
        raise HTTPException(404, "single sign-on is not configured")
    return cfg


def _redirect_uri(cfg: Config, request: Request) -> str:
    return cfg.oidc_redirect_url or str(request.url_for("oidc_callback"))


def _fail(message: str) -> RedirectResponse:
    response = RedirectResponse(f"/?sso_error={quote(message)}", status_code=303)
    response.delete_cookie(FLOW_COOKIE, path=FLOW_PATH)
    return response


@router.get("/auth/oidc/login")
def oidc_login(request: Request):
    cfg = _enabled()
    flow = oidc.new_flow()
    try:
        url = oidc.authorization_url(cfg, flow, _redirect_uri(cfg, request))
    except oidc.OidcError as exc:
        return _fail(str(exc))
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        FLOW_COOKIE,
        base64.urlsafe_b64encode(json.dumps(flow).encode()).decode(),
        max_age=FLOW_TTL,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite="lax",
        path=FLOW_PATH,
    )
    return response


def _read_flow(request: Request) -> dict | None:
    raw = request.cookies.get(FLOW_COOKIE)
    if not raw:
        return None
    try:
        flow = json.loads(base64.urlsafe_b64decode(raw))
    except ValueError:
        return None
    if not isinstance(flow, dict) or not all(isinstance(flow.get(k), str) for k in ("state", "nonce", "verifier")):
        return None
    return flow


@router.get("/auth/oidc/callback", name="oidc_callback")
def oidc_callback(request: Request, db: Session = Depends(get_db)):
    cfg = _enabled()
    params = request.query_params
    if params.get("error"):
        # anyone can craft this URL: show the standard error code only, never free text
        code = params["error"] if ERROR_CODE_RE.match(params["error"]) else "unknown_error"
        return _fail(f"the identity provider refused the login ({code})")
    flow = _read_flow(request)
    if flow is None or not params.get("state") or params["state"] != flow["state"]:
        return _fail("the login took too long or was started in another browser, please try again")
    if not params.get("code"):
        return _fail("the identity provider sent no login code")
    try:
        claims = oidc.fetch_claims(cfg, params["code"], flow, _redirect_uri(cfg, request))
        user = _account_for(cfg, db, claims)
    except oidc.OidcError as exc:
        log.info("single sign-on refused: %s", exc)
        return _fail(str(exc))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(FLOW_COOKIE, path=FLOW_PATH)
    open_session(db, user, request, response)
    return response


def _account_for(cfg: Config, db: Session, claims: dict) -> User:
    """The local account for these claims, created read-only on the first login."""
    if cfg.oidc_allowed_groups and not (oidc.groups_of(cfg, claims) & set(cfg.oidc_allowed_groups)):
        raise oidc.OidcError("your account is not in a group allowed to use AS-Stats")
    subject = str(claims["sub"])
    user = db.execute(select(User).where(User.oidc_subject == subject)).scalar_one_or_none()
    if user is not None:
        if not user.is_active:
            raise oidc.OidcError("your AS-Stats account is disabled")
        return user
    username = str(claims.get(cfg.oidc_username_claim) or "")
    if not USERNAME_RE.match(username):
        raise oidc.OidcError(f"the identity provider sent no usable '{cfg.oidc_username_claim}' for a user name")
    if db.execute(select(User).where(User.username == username)).scalar_one_or_none() is not None:
        # never hand an existing account to the identity provider
        raise oidc.OidcError(f"the user name '{username}' is already taken by another AS-Stats account")
    user = User(
        username=username,
        password_hash="",
        role=ROLE_READONLY,
        must_change_password=False,
        created_at=int(time.time()),
        oidc_subject=subject,
    )
    try:
        with db.begin_nested():
            db.add(user)
    except IntegrityError:
        # the same user finished a first login in another tab a moment ago
        user = db.execute(select(User).where(User.oidc_subject == subject)).scalar_one_or_none()
        if user is None:
            raise oidc.OidcError(f"the user name '{username}' is already taken by another AS-Stats account") from None
        return user
    log.info("created read-only account '%s' at its first single sign-on", username)
    return user
