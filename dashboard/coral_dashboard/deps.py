"""Shared FastAPI dependencies: database store, user session and role, CSRF, player token."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request

from .auth import (
    BOOTSTRAP_USER_ID,
    BOOTSTRAP_USERNAME,
    SESSION_COOKIE,
    Session,
    SessionSigner,
    hash_token,
)
from .config import Settings
from .db import connect
from .manifest import ManifestContext
from .ratelimit import LoginThrottle
from .repo import Store

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class LoginRequired(Exception):
    """Raised for unauthenticated dashboard requests; handled as a redirect or 401."""


@dataclass(frozen=True)
class CurrentUser:
    id: int
    username: str
    role: str
    session: Session

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def scope(self) -> int | None:
        """User id for the store's per-operator filters; None (everything) for admins."""
        return None if self.is_admin else self.id


@dataclass
class AppState:
    settings: Settings
    ctx: ManifestContext
    sessions: SessionSigner
    login_sessions: SessionSigner
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    login_throttle: LoginThrottle = field(default_factory=LoginThrottle)


def app_state(request: Request) -> AppState:
    return request.app.state.coral


def get_store(state: AppState = Depends(app_state)) -> Iterator[Store]:
    conn = connect(state.settings.db_path)
    try:
        yield Store(conn, state.ctx)
    finally:
        conn.close()


def session_user(state: AppState, store: Store, session: Session) -> CurrentUser | None:
    """The user behind a signed session, if it may still be used.

    A user that was disabled, or whose password changed (new session_epoch), loses
    its sessions. The .env admin (id 0) is valid only while there are no users.
    """
    if session.user_id == BOOTSTRAP_USER_ID:
        if state.settings.admin_password_hash and store.count_users() == 0:
            return CurrentUser(BOOTSTRAP_USER_ID, BOOTSTRAP_USERNAME, "admin", session)
        return None
    user = store.get_user(session.user_id)
    if user is None or user["disabled"] or user["session_epoch"] != session.epoch:
        return None
    return CurrentUser(user["id"], user["username"], user["role"], session)


async def require_user(
    request: Request,
    state: AppState = Depends(app_state),
    store: Store = Depends(get_store),
) -> CurrentUser:
    """Valid session of an enabled user; for unsafe methods also a valid CSRF token.

    The token comes from the X-CSRF-Token header (fetch requests, including the
    streaming upload whose body must not be read here) or the csrf_token form field.
    """
    session = state.sessions.load(request.cookies.get(SESSION_COOKIE))
    if session is None:
        raise LoginRequired()
    user = session_user(state, store, session)
    if user is None:
        raise LoginRequired()
    if request.method in UNSAFE_METHODS:
        token = request.headers.get("x-csrf-token")
        content_type = request.headers.get("content-type", "")
        if token is None and content_type.startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            token = (await request.form()).get("csrf_token")
        if not state.sessions.check_csrf(session, token if isinstance(token, str) else None):
            raise HTTPException(status_code=403, detail="Invalid CSRF token")
    return user


def require_admin(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    """Actions reserved to the admin role (spec 3.3)."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only an administrator can do this")
    return user


def require_player(request: Request, store: Store = Depends(get_store)) -> sqlite3.Row:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    player = store.get_active_player_by_token_hash(hash_token(token.strip()))
    if player is None:
        raise HTTPException(401, "Invalid or revoked token", headers={"WWW-Authenticate": "Bearer"})
    return player
