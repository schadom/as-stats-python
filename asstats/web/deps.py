"""Request dependencies: database session, current user, role checks."""

from __future__ import annotations

import hmac
import re
import time
from typing import Iterator

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import new_session
from ..models import ROLE_ADMIN, ROLE_READONLY, User, UserSession
from ..security import hash_password, new_token, random_password, token_hash

COOKIE_NAME = "asstats_session"
TOUCH_INTERVAL = 300
# Sent by the reverse proxy together with the user header, see _header_user().
PROXY_SECRET_HEADER = "X-AS-Stats-Proxy-Secret"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")


def get_db() -> Iterator[Session]:
    session = new_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _load_session(request: Request, db: Session) -> tuple[UserSession, User] | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    row = db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(UserSession.token_hash == token_hash(token))
    ).first()
    if row is None:
        return None
    sess, user = row
    now = int(time.time())
    if sess.expires_at < now or not user.is_active:
        return None
    if now - sess.last_seen > TOUCH_INTERVAL:
        sess.last_seen = now
        sess.expires_at = now + get_config().session_hours * 3600
    return sess, user


def _header_user(request: Request, db: Session) -> User | None:
    """User named by a trusted reverse proxy (e.g. authentik, Authelia, oauth2-proxy).

    Only active when ASSTATS_AUTH_HEADER and ASSTATS_AUTH_HEADER_SECRET are both set.
    The proxy must send the shared secret in X-AS-Stats-Proxy-Secret, so a client that
    reaches the web port directly cannot impersonate anyone by sending the user header.
    Unknown users are created on first sight unless ASSTATS_AUTH_AUTO_CREATE is off, so
    who may log in at all is decided by the proxy. With ASSTATS_AUTH_GROUPS_HEADER set, the
    role follows the proxy on every request: admin if the user is in one of
    ASSTATS_AUTH_ADMIN_GROUPS, read-only otherwise.
    """
    cfg = get_config()
    if not (cfg.auth_header and cfg.auth_header_secret):
        return None
    supplied = request.headers.get(PROXY_SECRET_HEADER, "")
    if not hmac.compare_digest(supplied.encode(), cfg.auth_header_secret.encode()):
        return None
    username = (request.headers.get(cfg.auth_header) or "").strip()
    if not _USERNAME_RE.match(username):
        return None
    role = None
    if cfg.auth_groups_header:
        groups = {g.strip() for g in re.split(r"[|,]", request.headers.get(cfg.auth_groups_header) or "")}
        role = ROLE_ADMIN if groups & set(cfg.auth_admin_groups) else ROLE_READONLY
    user = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
    if user is None:
        if not cfg.auth_auto_create:
            return None
        user = User(
            username=username,
            password_hash=hash_password(random_password()),
            role=role or ROLE_READONLY,
            is_active=True,
            must_change_password=False,
            created_at=int(time.time()),
        )
        db.add(user)
        db.flush()
    elif role is not None and user.role != role:
        user.role = role
    return user if user.is_active else None


def _new_session(request: Request, response: Response, db: Session, user: User) -> UserSession:
    cfg = get_config()
    now = int(time.time())
    token, hashed = new_token()
    sess = UserSession(
        token_hash=hashed,
        user_id=user.id,
        created_at=now,
        expires_at=now + cfg.session_hours * 3600,
        last_seen=now,
        ip=client_ip(request)[:64],
        user_agent=(request.headers.get("user-agent") or "")[:255],
    )
    db.add(sess)
    db.flush()
    user.last_login = now
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=cfg.session_hours * 3600,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite="lax",
        path="/",
    )
    return sess


def _authenticate(request: Request, response: Response, db: Session) -> tuple[UserSession, User] | None:
    # current_session and current_user can both run for one request; decide only once.
    if hasattr(request.state, "auth"):
        return request.state.auth
    found = _load_session(request, db)
    proxied = _header_user(request, db)
    if proxied is not None and (found is None or found[1].id != proxied.id):
        # No session yet, or one of a different user: the proxy decides who this is.
        found = _new_session(request, response, db, proxied), proxied
    request.state.auth = found
    return found


def current_session(request: Request, response: Response, db: Session = Depends(get_db)) -> UserSession:
    found = _authenticate(request, response, db)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not logged in")
    return found[0]


def current_user(request: Request, response: Response, db: Session = Depends(get_db)) -> User:
    found = _authenticate(request, response, db)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not logged in")
    user = found[1]
    if user.must_change_password and not request.url.path.startswith("/api/auth/"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "password_change_required")
    request.state.user = user
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != ROLE_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin role required")
    return user


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"
