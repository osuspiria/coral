"""Multiple dashboard users with two roles (spec 3.3, 7)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import pytest
from coral_dashboard.auth import SESSION_COOKIE, hash_password, hash_token
from coral_dashboard.repo import Conflict, NotFound
from dash_helpers import add_media, login

ADMIN_PW = "admin password long enough"
OP_PW = "operator password long"


@pytest.fixture(scope="module")
def hashes():
    return {"admin": hash_password(ADMIN_PW), "op": hash_password(OP_PW)}


@pytest.fixture
def fleet(app_store, hashes):
    """An admin, an operator managing `mine`, and a player `theirs` it does not manage."""
    s = app_store
    admin = s.create_user("boss", hashes["admin"], "admin")
    op = s.create_user("Maria", hashes["op"], "operator")
    mine = s.create_player("mine", hash_token("t1"))
    theirs = s.create_player("theirs", hash_token("t2"))
    s.grant_player(op, mine)
    own_pl = s.create_playlist("Op list", owner_user_id=op)
    admin_pl = s.create_playlist("Admin list")
    s.add_item(own_pl, add_media(s, 1))
    s.add_item(admin_pl, add_media(s, 2))
    return {
        "admin": admin,
        "op": op,
        "mine": mine,
        "theirs": theirs,
        "own_pl": own_pl,
        "admin_pl": admin_pl,
    }


def login_location(client, username, password):
    """Where a login attempt redirects: "/" on success, "/login?error=..." otherwise."""
    import re

    client.cookies.clear()
    page = client.get("/login").text
    token = re.search(r'name="csrf_token" value="([^"]*)"', page).group(1)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    return response.headers["location"]


def as_user(client, username, password):
    csrf = login(client, username, password)

    def post(path, **data):
        return client.post(path, data={"csrf_token": csrf, **data}, follow_redirects=False)

    return post


@pytest.fixture
def op(client, fleet):
    return as_user(client, "maria", OP_PW)


# ------------------------------------------------------------------ store


def test_users_in_the_store(store, hashes):
    uid = store.create_user("  Ana.Silva ", hashes["op"])
    assert store.get_user(uid)["username"] == "ana.silva"
    assert store.get_user(uid)["role"] == "operator"
    with pytest.raises(Conflict):
        store.create_user("ANA.SILVA", hashes["op"])
    for bad in ("", "a b", "x" * 65, "-x", "joão"):
        with pytest.raises(ValueError):
            store.create_user(bad, hashes["op"])
    with pytest.raises(ValueError):
        store.create_user("bob", hashes["op"], role="root")
    with pytest.raises(NotFound):
        store.get_user_by_username("nobody")

    pid = store.create_player("p0", hash_token("x"))
    other = store.create_player("p1", hash_token("y"))
    store.grant_player(uid, pid)
    store.grant_player(uid, pid)  # idempotent
    assert [p["label"] for p in store.list_players(uid)] == ["p0"]
    assert len(store.list_players()) == 2
    assert store.user_has_player(uid, pid) and not store.user_has_player(uid, other)
    assert store.list_users()[0]["players"] == "p0"
    with pytest.raises(NotFound):
        store.grant_player(uid, 999)
    assert store.ungrant_player(uid, pid)
    assert not store.ungrant_player(uid, pid)

    epoch = store.get_user(uid)["session_epoch"]
    store.set_user_password(uid, hashes["admin"])
    store.set_user_disabled(uid, True)
    row = store.get_user(uid)
    assert row["session_epoch"] == epoch + 2 and row["disabled"] == 1


def test_playlists_and_alerts_filtered_by_user(store, hashes):
    uid = store.create_user("op", hashes["op"])
    mine = store.create_player("mine", hash_token("a"))
    theirs = store.create_player("theirs", hash_token("b"))
    store.grant_player(uid, mine)
    store.create_playlist("Mine", owner_user_id=uid)
    store.create_playlist("Admins")
    assert [p["name"] for p in store.list_playlists(uid)] == ["Mine"]
    assert {p["owner_name"] for p in store.list_playlists()} == {"op", None}
    now = datetime(2026, 11, 15, tzinfo=UTC)
    store.open_alert(mine, "offline", "", now)
    store.open_alert(theirs, "offline", "", now)
    assert [a["label"] for a in store.list_alerts(user_id=uid)] == ["mine"]
    assert store.count_open_alerts(uid) == 1
    assert store.count_open_alerts() == 2


# ------------------------------------------------------------------ login


def test_env_admin_only_while_there_are_no_users(client, app_store, hashes):
    login(client)  # .env admin, empty users table
    assert client.get("/players").status_code == 200
    app_store.create_user("boss", hashes["admin"], "admin")
    # The open .env session stops working, and so does logging in with it.
    assert client.get("/players", follow_redirects=False).status_code == 303
    assert login_location(client, "admin", "correct horse battery staple").startswith("/login?")
    assert login_location(client, "BOSS", ADMIN_PW) == "/"  # usernames are case-insensitive
    assert client.get("/players").status_code == 200


def test_wrong_or_disabled_credentials(client, fleet, app_store):
    for username, password in (("maria", "wrong"), ("nobody", OP_PW), ("", OP_PW)):
        assert login_location(client, username, password).startswith("/login?error=")
    assert login_location(client, "maria", OP_PW) == "/"
    app_store.set_user_disabled(fleet["op"], True)
    assert login_location(client, "maria", OP_PW).startswith("/login?error=")


def test_disable_and_password_change_end_sessions(client, fleet, app_store, hashes):
    login(client, "maria", OP_PW)
    assert client.get("/players").status_code == 200
    app_store.set_user_password(fleet["op"], hashes["op"])
    assert client.get("/players", follow_redirects=False).status_code == 303
    login(client, "maria", OP_PW)
    app_store.set_user_disabled(fleet["op"], True)
    assert client.get("/players", follow_redirects=False).status_code == 303


def test_cookie_from_before_users_is_rejected(client, app):
    """Old cookies have no user id: forged ones fail the HMAC, real ones must log in."""
    signer = app.state.coral.sessions
    payload = base64.urlsafe_b64encode(json.dumps({"n": "x", "e": 2**40}).encode())
    old = f"{payload.decode()}.{signer._sign(payload)}"
    assert signer.load(old) is None
    client.cookies.set(SESSION_COOKIE, old)
    assert client.get("/players", follow_redirects=False).status_code == 303


# --------------------------------------------------------------- operator


def test_operator_sees_only_its_players_and_playlists(client, op, fleet):
    page = client.get("/players").text
    assert "mine" in page and "theirs" not in page
    assert 'href="/releases"' not in page and "maria (operator)" in page
    assert client.get(f"/players/{fleet['mine']}").status_code == 200
    assert client.get(f"/players/{fleet['theirs']}").status_code == 404
    lists = client.get("/playlists").text
    assert "Op list" in lists and "Admin list" not in lists
    assert client.get(f"/playlists/{fleet['own_pl']}").status_code == 200
    assert client.get(f"/playlists/{fleet['admin_pl']}").status_code == 404


def test_operator_actions_on_other_players_are_404(client, op, fleet):
    theirs = fleet["theirs"]
    for path, data in (
        (f"/players/{theirs}/commands", {"name": "sync-now"}),
        (f"/players/{theirs}/assign", {"playlist_id": str(fleet["own_pl"])}),
        (f"/players/{theirs}/unassign", {"clear": "no"}),
    ):
        assert op(path, **data).status_code == 404, path


def test_operator_admin_only_actions_are_403(client, op, fleet, app_store):
    mine = fleet["mine"]
    assert client.get("/releases").status_code == 403
    for path, data in (
        (f"/players/{mine}/commands", {"name": "reboot"}),
        (f"/players/{mine}/clear", {}),
        (f"/players/{mine}/resume", {}),
        (f"/players/{mine}/unassign", {"clear": "yes"}),
        (f"/players/{mine}/channel", {"channel": "canary"}),
        (f"/players/{mine}/version", {"version": ""}),
        (f"/players/{mine}/clear-failed", {}),
        ("/releases/channels/stable", {"version": ""}),
        (f"/media/{app_store.list_media()[0]['id']}/delete", {}),
    ):
        assert op(path, **data).status_code == 403, path
    assert app_store.get_player(mine)["cleared"] == 0
    page = client.get(f"/players/{mine}").text
    assert "reboot" not in page and "Clear screen" not in page and "Software update" not in page


def test_operator_allowed_actions(client, op, fleet, app_store):
    mine = fleet["mine"]
    assert op(f"/players/{mine}/commands", name="sync-now").status_code == 303
    assert op(f"/players/{mine}/commands", name="restart-player").status_code == 303
    assert [c["name"] for c in app_store.list_commands(mine)] == ["restart-player", "sync-now"]
    # Assign its own playlist; an admin playlist is out of reach.
    assert op(f"/players/{mine}/assign", playlist_id=str(fleet["own_pl"])).status_code == 303
    assert app_store.get_player(mine)["playlist_id"] == fleet["own_pl"]
    assert op(f"/players/{mine}/assign", playlist_id=str(fleet["admin_pl"])).status_code == 404
    assert op(f"/players/{mine}/unassign", clear="no").status_code == 303
    assert app_store.get_player(mine)["playlist_id"] is None
    # A new playlist belongs to the operator.
    op("/playlists", name="New one")
    created = [p for p in app_store.list_playlists() if p["name"] == "New one"][0]
    assert created["owner_user_id"] == fleet["op"]


def test_operator_cannot_undo_an_admin_clear(client, op, fleet, app_store):
    mine = fleet["mine"]
    app_store.set_cleared(mine, True)
    response = op(f"/players/{mine}/assign", playlist_id=str(fleet["own_pl"]))
    assert "error=" in response.headers["location"]
    assert app_store.get_player(mine)["cleared"] == 1
    assert "cleared by an administrator" in client.get(f"/players/{mine}").text


def test_operator_cannot_edit_a_playlist_on_a_foreign_player(client, op, fleet, app_store):
    """An admin put the operator's playlist on a player it does not manage."""
    own = fleet["own_pl"]
    app_store.assign_playlist(fleet["theirs"], own)
    item = app_store.list_items(own)[0]["id"]
    before = app_store.get_playlist(own)["playlist_hash"]
    for path, data in (
        (f"/playlists/{own}/rename", {"name": "x"}),
        (f"/playlists/{own}/items", {"media_id": str(app_store.list_media()[0]["id"])}),
        (f"/items/{item}/update", {"image_duration_s": "5"}),
        (f"/items/{item}/move", {"position": "1"}),
        (f"/items/{item}/remove", {}),
        (f"/playlists/{own}/delete", {}),
    ):
        response = op(path, **data)
        assert "error=" in response.headers["location"], path
    assert app_store.get_playlist(own)["playlist_hash"] == before
    assert app_store.get_playlist(own)["name"] == "Op list"
    page = client.get(f"/playlists/{own}").text
    assert "theirs" not in page and "1 player(s) you don" in page


def test_operator_items_of_other_playlists_are_404(client, op, fleet, app_store):
    item = app_store.list_items(fleet["admin_pl"])[0]["id"]
    for path in (f"/items/{item}/update", f"/items/{item}/move", f"/items/{item}/remove"):
        assert op(path, position="1").status_code == 404, path
    assert op(f"/playlists/{fleet['admin_pl']}/rename", name="x").status_code == 404


def test_operator_alerts_are_filtered(client, op, fleet, app_store):
    now = datetime(2026, 11, 15, tzinfo=UTC)
    app_store.open_alert(fleet["mine"], "disk_low", "mine disk", now)
    app_store.open_alert(fleet["theirs"], "disk_low", "theirs disk", now)
    page = client.get("/alerts").text
    assert "mine disk" in page and "theirs disk" not in page
    assert 'class="badge bad">1</span>' in client.get("/players").text


def test_admin_user_sees_everything(client, fleet):
    as_user(client, "boss", ADMIN_PW)
    page = client.get("/players").text
    assert "mine" in page and "theirs" in page and 'href="/releases"' in page
    assert client.get("/releases").status_code == 200
    lists = client.get("/playlists").text
    assert "Op list" in lists and "Admin list" in lists and "maria" in lists
