"""Dashboard web interface (server-rendered, vanilla HTML/CSS/JS).

Two roles (spec 3.3): admins see and do everything; operators see only the players
assigned to them and their own playlists. Anything outside an operator's reach is
404 (it does not reveal that it exists); actions reserved to admins are 403.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import media
from .alerts import TITLES
from .auth import (
    BOOTSTRAP_USER_ID,
    BOOTSTRAP_USERNAME,
    LOGIN_COOKIE,
    SESSION_COOKIE,
    burn_password_check,
    verify_password,
)
from .db import connect
from .deps import AppState, CurrentUser, app_state, get_store, require_admin, require_user
from .repo import CHANNELS, COMMANDS, Conflict, NotFound, Store

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

OPERATOR_COMMANDS = ("sync-now", "restart-player")


def _human_seconds(seconds: int | float | None) -> str:
    if seconds is None:
        return "never"
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    if seconds < 172800:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


STATIC_DIR = Path(__file__).parent / "static"


@functools.cache
def _static_url(name: str) -> str:
    """URL of a static file with a content hash, so a deploy is never hidden by the
    browser cache (the files only change with a deploy, which restarts the process)."""
    digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
    return f"/static/{name}?v={digest}"


templates.env.filters["human_seconds"] = _human_seconds
templates.env.globals["static_url"] = _static_url
router = APIRouter()
log = logging.getLogger(__name__)


def render(
    request: Request,
    name: str,
    user: CurrentUser | None,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    state: AppState = request.app.state.coral
    csrf = state.sessions.csrf_token(user.session) if user else ""
    if user is not None and "open_alert_count" not in context:
        conn = connect(state.settings.db_path)
        try:
            context["open_alert_count"] = Store(conn, state.ctx).count_open_alerts(user.scope)
        finally:
            conn.close()
    context.setdefault("notice", request.query_params.get("notice"))
    context.setdefault("error", request.query_params.get("error"))
    return templates.TemplateResponse(
        request,
        name,
        {"csrf_token": csrf, "logged_in": user is not None, "user": user, **context},
        status_code=status_code,
    )


def redirect(path: str, **params: str) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v})
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


def _set_cookie(response: Response, state: AppState, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        httponly=True,
        secure=state.settings.cookie_secure,
        samesite="strict",
        path="/",
    )


# ------------------------------------------------------------ access checks

FOREIGN_PLAYLIST = (
    "This playlist is assigned to a player you don't manage, so you can't change it."
    " Ask an administrator."
)


def _player(store: Store, user: CurrentUser, player_id: int) -> sqlite3.Row:
    """The player, if the user may see it (else 404, as if it did not exist)."""
    player = store.get_player(player_id)
    if not user.is_admin and not store.user_has_player(user.id, player_id):
        raise NotFound(f"Player {player_id} not found")
    return player


def _playlist(
    store: Store, user: CurrentUser, playlist_id: int, *, edit: bool = False
) -> sqlite3.Row:
    """The playlist, if the user may see it; with `edit`, Conflict if changing it
    would change a screen the operator does not manage."""
    playlist = store.get_playlist(playlist_id)
    if user.is_admin:
        return playlist
    if playlist["owner_user_id"] != user.id:
        raise NotFound(f"Playlist {playlist_id} not found")
    if edit and any(
        not store.user_has_player(user.id, p["id"]) for p in store.players_using(playlist_id)
    ):
        raise Conflict(FOREIGN_PLAYLIST)
    return playlist


def _item_playlist(store: Store, user: CurrentUser, item_id: int) -> int:
    """Playlist id of an item the user may see (edit access is checked by the caller)."""
    playlist_id = store.get_item(item_id)["playlist_id"]
    _playlist(store, user, playlist_id)
    return playlist_id


# ------------------------------------------------------------------ login


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, state: AppState = Depends(app_state)) -> HTMLResponse:
    cookie, login_session = state.login_sessions.issue()
    response = render(
        request, "login.html", None, login_csrf=state.login_sessions.csrf_token(login_session)
    )
    _set_cookie(response, state, LOGIN_COOKIE, cookie, 1800)
    return response


def _check_credentials(
    state: AppState, store: Store, username: str, password: str
) -> tuple[int, int] | None:
    """(user id, session epoch) for valid credentials, else None.

    While there are no users, only the .env admin ("admin") can log in.
    """
    username = username.strip().lower()
    if store.count_users() == 0:
        env_hash = state.settings.admin_password_hash
        if not env_hash:
            log.warning("Login refused: no users exist; create one with `signagectl user add`")
            burn_password_check(password)
            return None
        if username == BOOTSTRAP_USERNAME and verify_password(env_hash, password):
            return BOOTSTRAP_USER_ID, 0
        return None
    user = store.find_user(username)
    if user is None or user["disabled"]:
        burn_password_check(password)
        return None
    if not verify_password(user["password_hash"], password):
        return None
    return user["id"], user["session_epoch"]


@router.post("/login")
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(...),
    csrf_token: str = Form(""),
    state: AppState = Depends(app_state),
    store: Store = Depends(get_store),
) -> Response:
    login_session = state.login_sessions.load(request.cookies.get(LOGIN_COOKIE))
    if login_session is None or not state.login_sessions.check_csrf(login_session, csrf_token):
        return redirect("/login", error="Your login form expired. Please try again.")
    # Behind Caddy, uvicorn's --proxy-headers sets the real client address.
    ip = request.client.host if request.client else "unknown"
    wait = state.login_throttle.wait_seconds(ip)
    if wait > 0:
        log.warning("Login refused for %s: throttled for %.0f s more", ip, wait)
        return redirect(
            "/login", error=f"Too many failed attempts. Try again in {int(wait) + 1} seconds."
        )
    shown_name = username.strip().lower()[:64]
    result = _check_credentials(state, store, username, password)
    if result is None:
        failures = state.login_throttle.failure(ip)
        log.warning("Failed login for %r from %s (%d in a row)", shown_name, ip, failures)
        return redirect("/login", error="Wrong username or password.")
    state.login_throttle.success(ip)
    log.info("Login of %r from %s", shown_name, ip)
    user_id, epoch = result
    cookie, _ = state.sessions.issue(user_id, epoch)
    response = redirect("/")
    _set_cookie(response, state, SESSION_COOKIE, cookie, state.settings.session_hours * 3600)
    response.delete_cookie(LOGIN_COOKIE, path="/")
    return response


@router.post("/logout")
def logout(_user: CurrentUser = Depends(require_user)) -> Response:
    response = redirect("/login")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/")
def home(_user: CurrentUser = Depends(require_user)) -> Response:
    return redirect("/players")


@router.get("/players", response_class=HTMLResponse)
def players_page(
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    state: AppState = request.app.state.coral
    now = state.clock()
    rows = [
        (
            p,
            store.player_status(p, now, state.settings.heartbeat_interval_s),
            sorted(store.open_alerts(p["id"])),
        )
        for p in store.list_players(user.scope)
    ]
    return render(
        request, "players.html", user, rows=rows, playlists=store.list_playlists(user.scope)
    )


@router.get("/players/{player_id}", response_class=HTMLResponse)
def player_page(
    player_id: int,
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    state: AppState = request.app.state.coral
    player = _player(store, user, player_id)
    status = store.player_status(player, state.clock(), state.settings.heartbeat_interval_s)
    playlist = store.get_playlist(player["playlist_id"]) if player["playlist_id"] else None
    return render(
        request,
        "player.html",
        user,
        p=player,
        s=status,
        playlist=playlist,
        commands=store.list_commands(player_id),
        command_names=COMMANDS if user.is_admin else OPERATOR_COMMANDS,
        playlists=store.list_playlists(user.scope),
        releases=store.list_releases() if user.is_admin else [],
        channel_names=CHANNELS,
        target_version=store.target_version(player),
        desired_version=store.effective_desired_version(player),
    )


@router.post("/players/{player_id}/commands")
def send_command(
    player_id: int,
    name: str = Form(...),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    """Queue a command from the closed list (spec 5.2); operators: no reboot."""
    _player(store, user, player_id)
    if not user.is_admin and name not in OPERATOR_COMMANDS:
        raise HTTPException(status_code=403, detail="Only an administrator can do this")
    try:
        store.queue_command(player_id, name)
    except (ValueError, Conflict) as exc:
        return redirect(f"/players/{player_id}", error=str(exc))
    return redirect(
        f"/players/{player_id}",
        notice=f"{name} queued. It reaches the player at its next heartbeat"
        " and expires if not delivered within 15 minutes.",
    )


# ------------------------------------------------------------------ media


@router.get("/media", response_class=HTMLResponse)
def media_page(
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    return render(request, "media.html", user, media=store.list_media())


@router.put("/media/upload")
async def upload_media(
    request: Request,
    filename: str = Query(..., max_length=255),
    _user: CurrentUser = Depends(require_user),
    state: AppState = Depends(app_state),
    store: Store = Depends(get_store),
) -> JSONResponse:
    """Raw-body streaming upload (sent by app.js with fetch). The library is shared."""
    try:
        tmp, sha256, size = await media.receive_upload(request.stream(), state.settings)
        media_id, duplicate = await run_in_threadpool(
            media.ingest, store, state.settings, tmp, sha256, size, filename
        )
    except media.Rejected as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    return JSONResponse({"id": media_id, "sha256": sha256, "duplicate": duplicate})


@router.post("/media/{media_id}/delete")
def delete_media(
    media_id: int,
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    store.delete_media(media_id)
    return redirect(
        "/media",
        notice="Media removed from the library. Playlists using it keep playing it.",
    )


# -------------------------------------------------------------- playlists

EMPTY_ASSIGNED_WARNING = "This won't clear the screens. Use Clear screen if that's what you want."


def _opt_str(value: str) -> str | None:
    value = value.strip()
    return value or None


def _opt_int(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{value!r} is not a whole number") from exc


@router.get("/playlists", response_class=HTMLResponse)
def playlists_page(
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    return render(request, "playlists.html", user, playlists=store.list_playlists(user.scope))


@router.post("/playlists")
def create_playlist(
    name: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    try:
        playlist_id = store.create_playlist(name, owner_user_id=user.scope)
    except ValueError as exc:
        return redirect("/playlists", error=str(exc))
    return redirect(f"/playlists/{playlist_id}", notice="Playlist created.")


@router.get("/playlists/{playlist_id}", response_class=HTMLResponse)
def playlist_page(
    playlist_id: int,
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    playlist = _playlist(store, user, playlist_id)
    items = store.list_items(playlist_id)
    players = store.players_using(playlist_id)
    visible = [p for p in players if user.is_admin or store.user_has_player(user.id, p["id"])]
    return render(
        request,
        "playlist.html",
        user,
        playlist=playlist,
        items=items,
        players=visible,
        hidden_players=len(players) - len(visible),
        media=store.list_media(),
        empty_warning=EMPTY_ASSIGNED_WARNING if players and not items else None,
        default_image_duration=request.app.state.coral.settings.default_image_duration_s,
        timezone=request.app.state.coral.settings.timezone,
    )


@router.post("/playlists/{playlist_id}/rename")
def rename_playlist(
    playlist_id: int,
    name: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    try:
        _playlist(store, user, playlist_id, edit=True)
        store.rename_playlist(playlist_id, name)
    except (ValueError, Conflict) as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    return redirect(f"/playlists/{playlist_id}", notice="Playlist renamed.")


@router.post("/playlists/{playlist_id}/delete")
def delete_playlist(
    playlist_id: int,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    try:
        _playlist(store, user, playlist_id, edit=True)
        store.delete_playlist(playlist_id)
    except Conflict as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    return redirect("/playlists", notice="Playlist deleted.")


@router.post("/playlists/{playlist_id}/items")
def add_item(
    playlist_id: int,
    media_id: int = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    image_duration_s: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    try:
        _playlist(store, user, playlist_id, edit=True)
        store.add_item(
            playlist_id,
            media_id,
            _opt_str(start_date),
            _opt_str(end_date),
            _opt_int(image_duration_s),
        )
    except (ValueError, Conflict) as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    return redirect(f"/playlists/{playlist_id}", notice="Item added.")


@router.post("/items/{item_id}/update")
def update_item(
    item_id: int,
    start_date: str = Form(""),
    end_date: str = Form(""),
    image_duration_s: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    playlist_id = _item_playlist(store, user, item_id)
    try:
        _playlist(store, user, playlist_id, edit=True)
        store.update_item(
            item_id, _opt_str(start_date), _opt_str(end_date), _opt_int(image_duration_s)
        )
    except (ValueError, Conflict) as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    return redirect(f"/playlists/{playlist_id}", notice="Item updated.")


@router.post("/items/{item_id}/move")
def move_item(
    item_id: int,
    position: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    playlist_id = _item_playlist(store, user, item_id)
    try:
        _playlist(store, user, playlist_id, edit=True)
        new_position = _opt_int(position)
        if new_position is None:
            raise ValueError("Enter a position")
        store.move_item(item_id, new_position)
    except (ValueError, Conflict) as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    return redirect(f"/playlists/{playlist_id}")


@router.post("/items/{item_id}/remove")
def remove_item(
    item_id: int,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    playlist_id = _item_playlist(store, user, item_id)
    try:
        _playlist(store, user, playlist_id, edit=True)
    except Conflict as exc:
        return redirect(f"/playlists/{playlist_id}", error=str(exc))
    store.remove_item(item_id)
    if not store.list_items(playlist_id) and store.players_using(playlist_id):
        return redirect(f"/playlists/{playlist_id}", error=EMPTY_ASSIGNED_WARNING)
    return redirect(f"/playlists/{playlist_id}", notice="Item removed.")


# ---------------------------------------------------------------- players


@router.post("/players/{player_id}/assign")
def assign_playlist(
    player_id: int,
    playlist_id: str = Form(""),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    player = _player(store, user, player_id)
    try:
        target = _opt_int(playlist_id)
        if target is None:
            raise ValueError("Choose a playlist")
        _playlist(store, user, target)
        # Assigning ends an explicit clear, which only an admin may undo.
        if player["cleared"] and not user.is_admin:
            raise ValueError(
                "An administrator cleared this screen. Ask an administrator to resume it."
            )
        store.assign_playlist(player_id, target)
    except ValueError as exc:
        return redirect(f"/players/{player_id}", error=str(exc))
    notice = "Playlist assigned."
    if not store.list_items(target):
        notice += " " + EMPTY_ASSIGNED_WARNING
    return redirect(f"/players/{player_id}", notice=notice)


@router.post("/players/{player_id}/unassign")
def unassign_playlist(
    player_id: int,
    clear: str = Form(...),
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> Response:
    """Unassigning asks "Clear the screen too?": clear=yes is an explicit clear
    (admins only), clear=no keeps the player's last list."""
    _player(store, user, player_id)
    if clear not in {"yes", "no"}:
        return redirect(f"/players/{player_id}", error="Choose whether to clear the screen.")
    if clear == "yes" and not user.is_admin:
        raise HTTPException(status_code=403, detail="Only an administrator can do this")
    store.unassign_playlist(player_id, clear=clear == "yes")
    if clear == "yes":
        return redirect(f"/players/{player_id}", notice="Playlist unassigned and screen cleared.")
    return redirect(
        f"/players/{player_id}", notice="Playlist unassigned. The player keeps its last list."
    )


@router.post("/players/{player_id}/clear")
def clear_screen(
    player_id: int,
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    store.set_cleared(player_id, True)
    return redirect(
        f"/players/{player_id}",
        notice="Screen cleared. The player cuts to the fallback image at its next heartbeat.",
    )


@router.post("/players/{player_id}/resume")
def resume_screen(
    player_id: int,
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    store.set_cleared(player_id, False)
    return redirect(f"/players/{player_id}", notice="Screen resumed.")


# --------------------------------------------------------------- releases


@router.get("/releases", response_class=HTMLResponse)
def releases_page(
    request: Request,
    user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    counts: dict[str, int] = {}
    for player in store.list_players():
        if not player["revoked"]:
            counts[player["channel"]] = counts.get(player["channel"], 0) + 1
    return render(
        request,
        "releases.html",
        user,
        releases=store.list_releases(),
        channels=store.list_channels(),
        channel_counts=counts,
    )


@router.post("/releases/channels/{channel}")
def set_channel_version(
    channel: str,
    version: str = Form(""),
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    try:
        store.set_channel_version(channel, _opt_str(version))
    except (ValueError, NotFound) as exc:
        return redirect("/releases", error=str(exc))
    return redirect("/releases", notice=f"Channel {channel} set to {version or 'none'}.")


@router.post("/players/{player_id}/channel")
def set_player_channel(
    player_id: int,
    channel: str = Form(...),
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    try:
        store.set_player_channel(player_id, channel)
    except ValueError as exc:
        return redirect(f"/players/{player_id}", error=str(exc))
    return redirect(f"/players/{player_id}", notice=f"Channel set to {channel}.")


@router.post("/players/{player_id}/version")
def set_player_version(
    player_id: int,
    version: str = Form(""),
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    try:
        store.set_player_version(player_id, _opt_str(version))
    except NotFound as exc:
        return redirect(f"/players/{player_id}", error=str(exc))
    return redirect(f"/players/{player_id}", notice="Software version updated.")


@router.post("/players/{player_id}/clear-failed")
def clear_failed_version(
    player_id: int,
    _user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
) -> Response:
    store.clear_failed_version(player_id)
    return redirect(f"/players/{player_id}", notice="The failed version may be tried again.")


# ----------------------------------------------------------------- alerts


@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(
    request: Request,
    user: CurrentUser = Depends(require_user),
    store: Store = Depends(get_store),
) -> HTMLResponse:
    all_alerts = store.list_alerts(limit=200, user_id=user.scope)
    return render(
        request,
        "alerts.html",
        user,
        open_alerts=[a for a in all_alerts if a["resolved_at"] is None],
        resolved=[a for a in all_alerts if a["resolved_at"] is not None][:50],
        titles=TITLES,
        ntfy_configured=bool(request.app.state.coral.settings.ntfy_url),
    )
