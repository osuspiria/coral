"""Data access layer. All SQL lives here and always uses bound parameters.

Every mutation that can change what a player sees refreshes the stored
`playlist_hash` inside the same transaction.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .auth import ROLES, normalize_username
from .db import now_iso, transaction
from .manifest import ManifestContext, build_manifest

COMMANDS = ("sync-now", "restart-player", "reboot")
COMMAND_TTL = timedelta(minutes=15)
OFFLINE_FACTOR = 3  # offline after 3 missed heartbeats (spec 3.3)
CHANNELS = ("canary", "stable")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
FAILED_UPDATE_STATES = ("rolled_back", "rejected")


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


_ITEM_COLUMNS = """
    pi.id, pi.playlist_id, pi.media_id, pi.position, pi.start_date, pi.end_date,
    pi.image_duration_s, m.sha256, m.stored_name, m.original_name, m.kind, m.size,
    m.duration_s, m.width, m.height, m.deleted_at
"""


@dataclass(frozen=True)
class PlayerStatus:
    online: bool
    seen_ago_s: int | None
    state: dict[str, Any]
    desired_hash: str | None
    in_sync: bool


@dataclass
class Store:
    conn: sqlite3.Connection
    ctx: ManifestContext

    # ---------------------------------------------------------------- media

    def add_media(self, **fields: Any) -> int:
        """Insert a media row, or revive a soft-deleted one with the same sha256."""
        with transaction(self.conn):
            existing = self.conn.execute(
                "SELECT id FROM media WHERE sha256 = ?", (fields["sha256"],)
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE media SET deleted_at = NULL WHERE id = ?", (existing["id"],)
                )
                return int(existing["id"])
            cur = self.conn.execute(
                "INSERT INTO media (sha256, stored_name, original_name, kind, size, duration_s,"
                " codec, width, height, created_at)"
                " VALUES (:sha256, :stored_name, :original_name, :kind, :size, :duration_s,"
                " :codec, :width, :height, :created_at)",
                {"created_at": now_iso(), **fields},
            )
            return int(cur.lastrowid)

    def get_media_by_sha(self, sha256: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM media WHERE sha256 = ?", (sha256,)).fetchone()

    def get_media(self, media_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            raise NotFound(f"Media {media_id} not found")
        return row

    def list_media(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT m.*, (SELECT COUNT(*) FROM playlist_items pi WHERE pi.media_id = m.id)"
            " AS uses FROM media m WHERE m.deleted_at IS NULL"
            " ORDER BY m.created_at DESC, m.id DESC"
        ).fetchall()

    def delete_media(self, media_id: int) -> None:
        """Remove media from the library. Playlists that use it keep working; the
        physical file is collected later through `media_to_collect`."""
        self.get_media(media_id)
        self.conn.execute(
            "UPDATE media SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (now_iso(), media_id),
        )

    def media_to_collect(self, grace_days: int) -> list[sqlite3.Row]:
        """Deleted media past the grace period that no playlist references."""
        cutoff = (datetime.now(UTC) - timedelta(days=grace_days)).replace(microsecond=0)
        return self.conn.execute(
            "SELECT m.* FROM media m WHERE m.deleted_at IS NOT NULL AND m.deleted_at <= ?"
            " AND NOT EXISTS (SELECT 1 FROM playlist_items pi WHERE pi.media_id = m.id)",
            (cutoff.isoformat(),),
        ).fetchall()

    def purge_media_row(self, media_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM media WHERE id = ? AND deleted_at IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM playlist_items WHERE media_id = ?)",
            (media_id, media_id),
        )
        return cur.rowcount == 1

    # ------------------------------------------------------------ playlists

    def create_playlist(self, name: str, owner_user_id: int | None = None) -> int:
        """`owner_user_id` is the operator who owns it; None means the admins."""
        name = _clean_name(name)
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO playlists (name, owner_user_id, created_at) VALUES (?, ?, ?)",
                (name, owner_user_id, now_iso()),
            )
            playlist_id = int(cur.lastrowid)
            self._refresh_hash(playlist_id)
            return playlist_id

    def rename_playlist(self, playlist_id: int, name: str) -> None:
        name = _clean_name(name)
        self.get_playlist(playlist_id)
        self.conn.execute("UPDATE playlists SET name = ? WHERE id = ?", (name, playlist_id))

    def delete_playlist(self, playlist_id: int) -> None:
        with transaction(self.conn):
            self.get_playlist(playlist_id)
            players = self.players_using(playlist_id)
            if players:
                labels = ", ".join(p["label"] for p in players)
                raise Conflict(f"Playlist is assigned to: {labels}. Unassign it first.")
            # Revoked players may still point at it; detach them.
            self.conn.execute(
                "UPDATE players SET playlist_id = NULL WHERE playlist_id = ?", (playlist_id,)
            )
            self.conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))

    def get_playlist(self, playlist_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        if row is None:
            raise NotFound(f"Playlist {playlist_id} not found")
        return row

    def list_playlists(self, owner_user_id: int | None = None) -> list[sqlite3.Row]:
        """All playlists, or only those owned by the operator `owner_user_id`."""
        where = "" if owner_user_id is None else "WHERE p.owner_user_id = ?"
        params = () if owner_user_id is None else (owner_user_id,)
        return self.conn.execute(
            "SELECT p.*, u.username AS owner_name,"  # noqa: S608 (fixed where clause)
            " (SELECT COUNT(*) FROM playlist_items pi WHERE pi.playlist_id = p.id) AS item_count,"
            " (SELECT COUNT(*) FROM players pl WHERE pl.playlist_id = p.id AND pl.revoked = 0)"
            " AS player_count"
            f" FROM playlists p LEFT JOIN users u ON u.id = p.owner_user_id {where}"
            " ORDER BY p.name COLLATE NOCASE, p.id",
            params,
        ).fetchall()

    def players_using(self, playlist_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM players WHERE playlist_id = ? AND revoked = 0 ORDER BY label",
            (playlist_id,),
        ).fetchall()

    def list_items(self, playlist_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"SELECT {_ITEM_COLUMNS} FROM playlist_items pi"  # noqa: S608 (constant columns)
            " JOIN media m ON m.id = pi.media_id"
            " WHERE pi.playlist_id = ? ORDER BY pi.position, pi.id",
            (playlist_id,),
        ).fetchall()

    def get_item(self, item_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM playlist_items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise NotFound(f"Playlist item {item_id} not found")
        return row

    def add_item(
        self,
        playlist_id: int,
        media_id: int,
        start_date: str | None = None,
        end_date: str | None = None,
        image_duration_s: int | None = None,
    ) -> int:
        _check_dates(start_date, end_date)
        _check_duration(image_duration_s)
        with transaction(self.conn):
            self.get_playlist(playlist_id)
            media = self.get_media(media_id)
            if media["deleted_at"] is not None:
                raise Conflict("Media was deleted from the library")
            position = self.conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM playlist_items WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()[0]
            cur = self.conn.execute(
                "INSERT INTO playlist_items"
                " (playlist_id, media_id, position, start_date, end_date, image_duration_s)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (playlist_id, media_id, position, start_date, end_date, image_duration_s),
            )
            self._refresh_hash(playlist_id)
            return int(cur.lastrowid)

    def update_item(
        self,
        item_id: int,
        start_date: str | None,
        end_date: str | None,
        image_duration_s: int | None,
    ) -> None:
        _check_dates(start_date, end_date)
        _check_duration(image_duration_s)
        with transaction(self.conn):
            item = self.get_item(item_id)
            self.conn.execute(
                "UPDATE playlist_items SET start_date = ?, end_date = ?, image_duration_s = ?"
                " WHERE id = ?",
                (start_date, end_date, image_duration_s, item_id),
            )
            self._refresh_hash(item["playlist_id"])

    def move_item(self, item_id: int, new_position: int) -> None:
        """Move an item to `new_position` (1-based, clamped) and renumber the rest."""
        with transaction(self.conn):
            item = self.get_item(item_id)
            ids = self._item_ids(item["playlist_id"])
            ids.remove(item_id)
            index = min(max(new_position, 1), len(ids) + 1) - 1
            ids.insert(index, item_id)
            self._renumber(ids)
            self._refresh_hash(item["playlist_id"])

    def remove_item(self, item_id: int) -> None:
        with transaction(self.conn):
            item = self.get_item(item_id)
            self.conn.execute("DELETE FROM playlist_items WHERE id = ?", (item_id,))
            self._renumber(self._item_ids(item["playlist_id"]))
            self._refresh_hash(item["playlist_id"])

    def _item_ids(self, playlist_id: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT id FROM playlist_items WHERE playlist_id = ? ORDER BY position, id",
            (playlist_id,),
        )
        return [r["id"] for r in rows]

    def _renumber(self, ids: list[int]) -> None:
        self.conn.executemany(
            "UPDATE playlist_items SET position = ? WHERE id = ?",
            [(pos, item_id) for pos, item_id in enumerate(ids, start=1)],
        )

    def _refresh_hash(self, playlist_id: int) -> str:
        manifest = build_manifest(
            self.list_items(playlist_id), self.ctx, assigned=True, cleared=False
        )
        self.conn.execute(
            "UPDATE playlists SET playlist_hash = ? WHERE id = ?",
            (manifest["playlist_hash"], playlist_id),
        )
        return manifest["playlist_hash"]

    def refresh_all_hashes(self) -> None:
        """Recompute every stored hash (the manifest also depends on settings)."""
        with transaction(self.conn):
            for row in self.conn.execute("SELECT id FROM playlists").fetchall():
                self._refresh_hash(row["id"])

    # -------------------------------------------------------------- players

    def create_player(
        self, label: str, token_hash: str, location: str = "", playlist_id: int | None = None
    ) -> int:
        label = _clean_name(label)
        with transaction(self.conn):
            if playlist_id is not None:
                self.get_playlist(playlist_id)
            try:
                cur = self.conn.execute(
                    "INSERT INTO players (label, location, playlist_id, token_hash, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (label, location.strip(), playlist_id, token_hash, now_iso()),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict(f"A player labelled {label!r} already exists") from exc
            return int(cur.lastrowid)

    def get_player(self, player_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM players WHERE id = ?", (player_id,)).fetchone()
        if row is None:
            raise NotFound(f"Player {player_id} not found")
        return row

    def get_active_player_by_token_hash(self, token_hash: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM players WHERE token_hash = ? AND revoked = 0", (token_hash,)
        ).fetchone()

    def list_players(self, user_id: int | None = None) -> list[sqlite3.Row]:
        """All players, or only those assigned to the operator `user_id`."""
        where = ""
        params: tuple[Any, ...] = ()
        if user_id is not None:
            where = "WHERE pl.id IN (SELECT player_id FROM user_players WHERE user_id = ?)"
            params = (user_id,)
        return self.conn.execute(
            "SELECT pl.*, p.name AS playlist_name FROM players pl"  # noqa: S608 (fixed where)
            f" LEFT JOIN playlists p ON p.id = pl.playlist_id {where}"
            " ORDER BY pl.revoked, pl.label COLLATE NOCASE",
            params,
        ).fetchall()

    def revoke_player(self, player_id: int) -> None:
        self.get_player(player_id)
        self.conn.execute("UPDATE players SET revoked = 1 WHERE id = ?", (player_id,))
        self.resolve_all_alerts(player_id, datetime.now(UTC))

    def assign_playlist(self, player_id: int, playlist_id: int) -> None:
        """Assign a playlist. Assigning always ends an explicit clear."""
        with transaction(self.conn):
            self.get_player(player_id)
            self.get_playlist(playlist_id)
            self.conn.execute(
                "UPDATE players SET playlist_id = ?, cleared = 0 WHERE id = ?",
                (playlist_id, player_id),
            )

    def unassign_playlist(self, player_id: int, *, clear: bool) -> None:
        """Remove the playlist. Without `clear` the player keeps its last list."""
        with transaction(self.conn):
            self.get_player(player_id)
            self.conn.execute(
                "UPDATE players SET playlist_id = NULL, cleared = ? WHERE id = ?",
                (1 if clear else 0, player_id),
            )

    def set_cleared(self, player_id: int, cleared: bool) -> None:
        """Explicit "Clear screen" (True) or "Resume" (False)."""
        self.get_player(player_id)
        self.conn.execute(
            "UPDATE players SET cleared = ? WHERE id = ?", (1 if cleared else 0, player_id)
        )

    def player_etag(self, player: sqlite3.Row) -> str:
        """Hash of the player's current manifest, without loading the items."""
        assigned = player["playlist_id"] is not None
        cleared = bool(player["cleared"])
        if assigned and not cleared:
            return self.get_playlist(player["playlist_id"])["playlist_hash"]
        return build_manifest([], self.ctx, assigned=assigned, cleared=cleared)["playlist_hash"]

    def player_manifest(self, player: sqlite3.Row) -> dict[str, Any]:
        assigned = player["playlist_id"] is not None
        cleared = bool(player["cleared"])
        rows = self.list_items(player["playlist_id"]) if assigned and not cleared else []
        return build_manifest(rows, self.ctx, assigned=assigned, cleared=cleared)

    def player_may_download(self, player: sqlite3.Row, sha256: str) -> bool:
        if player["playlist_id"] is None or player["cleared"]:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM playlist_items pi JOIN media m ON m.id = pi.media_id"
            " WHERE pi.playlist_id = ? AND m.sha256 = ? LIMIT 1",
            (player["playlist_id"], sha256),
        ).fetchone()
        return row is not None

    # ---------------------------------------------------- heartbeat, commands

    def record_heartbeat(self, player_id: int, state: dict[str, Any], now: datetime) -> None:
        mpv = state.get("mpv") or {}
        bad = mpv.get("state") != "playing" and not state.get("cleared")
        self.conn.execute(
            "UPDATE players SET last_seen = ?, last_state = ?,"
            " mpv_bad_streak = CASE WHEN ? THEN mpv_bad_streak + 1 ELSE 0 END WHERE id = ?",
            (_iso(now), json.dumps(state, sort_keys=True), bad, player_id),
        )

    # --------------------------------------------------------------- alerts

    def open_alerts(self, player_id: int) -> dict[str, sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM alerts WHERE player_id = ? AND resolved_at IS NULL", (player_id,)
        ).fetchall()
        return {r["kind"]: r for r in rows}

    def open_alert(self, player_id: int, kind: str, detail: str, now: datetime) -> int | None:
        try:
            cur = self.conn.execute(
                "INSERT INTO alerts (player_id, kind, detail, opened_at) VALUES (?, ?, ?, ?)",
                (player_id, kind, detail[:500], _iso(now)),
            )
        except sqlite3.IntegrityError:
            return None  # already open (unique index): no duplicates
        return int(cur.lastrowid)

    def resolve_alert(self, alert_id: int, now: datetime) -> None:
        self.conn.execute(
            "UPDATE alerts SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL",
            (_iso(now), alert_id),
        )

    def resolve_all_alerts(self, player_id: int, now: datetime) -> None:
        self.conn.execute(
            "UPDATE alerts SET resolved_at = ? WHERE player_id = ? AND resolved_at IS NULL",
            (_iso(now), player_id),
        )

    def list_alerts(
        self, *, open_only: bool = False, limit: int = 100, user_id: int | None = None
    ) -> list[sqlite3.Row]:
        """Alerts of all players, or only of the operator `user_id`'s players."""
        where, params = _alert_filter(open_only, user_id)
        return self.conn.execute(
            "SELECT a.*, p.label FROM alerts a JOIN players p ON p.id = a.player_id "  # noqa: S608
            f"{where} ORDER BY a.resolved_at IS NOT NULL, a.opened_at DESC, a.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()

    def count_open_alerts(self, user_id: int | None = None) -> int:
        where, params = _alert_filter(True, user_id)
        return self.conn.execute(
            f"SELECT COUNT(*) FROM alerts a {where}",  # noqa: S608 (fixed clauses)
            params,
        ).fetchone()[0]

    def alerts_to_notify(self) -> list[sqlite3.Row]:
        """Openings not notified yet, then resolutions of notified alerts."""
        return self.conn.execute(
            "SELECT a.*, p.label, p.location FROM alerts a JOIN players p ON p.id = a.player_id"
            " WHERE a.notified_at IS NULL"
            " OR (a.resolved_at IS NOT NULL AND a.resolve_notified_at IS NULL)"
            " ORDER BY a.id"
        ).fetchall()

    def mark_alert_notified(self, alert_id: int, now: datetime, *, resolution: bool) -> None:
        column = "resolve_notified_at" if resolution else "notified_at"
        self.conn.execute(
            f"UPDATE alerts SET {column} = ? WHERE id = ?",  # noqa: S608 (fixed column)
            (_iso(now), alert_id),
        )

    def queue_command(self, player_id: int, name: str, now: datetime | None = None) -> int:
        if name not in COMMANDS:
            raise ValueError(f"Unknown command {name!r}")
        player = self.get_player(player_id)
        if player["revoked"]:
            raise Conflict("The player is revoked")
        cur = self.conn.execute(
            "INSERT INTO player_commands (player_id, name, created_at) VALUES (?, ?, ?)",
            (player_id, name, _iso(now or datetime.now(UTC))),
        )
        return int(cur.lastrowid)

    def deliver_commands(self, player_id: int, now: datetime) -> list[sqlite3.Row]:
        """Open commands for a heartbeat. Commands never delivered within COMMAND_TTL
        expire first; delivered but unacknowledged ones are sent again (the player
        ignores ids it already executed)."""
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE player_commands SET expired_at = ? WHERE player_id = ?"
                " AND delivered_at IS NULL AND acked_at IS NULL AND expired_at IS NULL"
                " AND created_at <= ?",
                (_iso(now), player_id, _iso(now - COMMAND_TTL)),
            )
            rows = self.conn.execute(
                "SELECT * FROM player_commands WHERE player_id = ?"
                " AND acked_at IS NULL AND expired_at IS NULL ORDER BY id",
                (player_id,),
            ).fetchall()
            self.conn.execute(
                "UPDATE player_commands SET delivered_at = ? WHERE player_id = ?"
                " AND delivered_at IS NULL AND acked_at IS NULL AND expired_at IS NULL",
                (_iso(now), player_id),
            )
            return rows

    def ack_commands(self, player_id: int, ids: list[int], now: datetime) -> None:
        self.conn.executemany(
            "UPDATE player_commands SET acked_at = ? WHERE id = ? AND player_id = ?"
            " AND acked_at IS NULL",
            [(_iso(now), command_id, player_id) for command_id in ids],
        )

    def list_commands(self, player_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM player_commands WHERE player_id = ? ORDER BY id DESC LIMIT ?",
            (player_id, limit),
        ).fetchall()

    def player_status(
        self, player: sqlite3.Row, now: datetime, heartbeat_interval_s: int
    ) -> PlayerStatus:
        """Online/offline is computed here from last_seen, never stored."""
        state: dict[str, Any] = {}
        if player["last_state"]:
            try:
                state = json.loads(player["last_state"])
            except ValueError:
                state = {}
        seen_ago = None
        if player["last_seen"]:
            seen_ago = max(
                0, int((now - datetime.fromisoformat(player["last_seen"])).total_seconds())
            )
        online = seen_ago is not None and seen_ago <= OFFLINE_FACTOR * heartbeat_interval_s
        desired = None if player["revoked"] else self.player_etag(player)
        return PlayerStatus(
            online=online,
            seen_ago_s=seen_ago,
            state=state,
            desired_hash=desired,
            in_sync=bool(state) and state.get("playlist_hash_seen") == desired,
        )

    # ---------------------------------------------------------------- users

    def create_user(self, username: str, password_hash: str, role: str = "operator") -> int:
        username = normalize_username(username)
        if role not in ROLES:
            raise ValueError(f"Unknown role {role!r}")
        try:
            cur = self.conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, password_hash, role, now_iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict(f"User {username!r} already exists") from exc
        return int(cur.lastrowid)

    def get_user(self, user_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def find_user(self, username: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
        ).fetchone()

    def get_user_by_username(self, username: str) -> sqlite3.Row:
        row = self.find_user(username)
        if row is None:
            raise NotFound(f"User {username!r} not found")
        return row

    def count_users(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def list_users(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT u.*, (SELECT GROUP_CONCAT(p.label, ', ') FROM user_players up"
            " JOIN players p ON p.id = up.player_id WHERE up.user_id = u.id) AS players"
            " FROM users u ORDER BY u.username"
        ).fetchall()

    def set_user_password(self, user_id: int, password_hash: str) -> None:
        """New password; ends the user's open sessions."""
        cur = self.conn.execute(
            "UPDATE users SET password_hash = ?, session_epoch = session_epoch + 1 WHERE id = ?",
            (password_hash, user_id),
        )
        if cur.rowcount != 1:
            raise NotFound(f"User {user_id} not found")

    def set_user_disabled(self, user_id: int, disabled: bool) -> None:
        """Disable (ending open sessions) or enable a user."""
        cur = self.conn.execute(
            "UPDATE users SET disabled = ?, session_epoch = session_epoch + 1 WHERE id = ?",
            (1 if disabled else 0, user_id),
        )
        if cur.rowcount != 1:
            raise NotFound(f"User {user_id} not found")

    def grant_player(self, user_id: int, player_id: int) -> None:
        with transaction(self.conn):
            if self.get_user(user_id) is None:
                raise NotFound(f"User {user_id} not found")
            self.get_player(player_id)
            self.conn.execute(
                "INSERT OR IGNORE INTO user_players (user_id, player_id) VALUES (?, ?)",
                (user_id, player_id),
            )

    def ungrant_player(self, user_id: int, player_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM user_players WHERE user_id = ? AND player_id = ?", (user_id, player_id)
        )
        return cur.rowcount == 1

    def user_has_player(self, user_id: int, player_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM user_players WHERE user_id = ? AND player_id = ?",
            (user_id, player_id),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------- releases

    def add_release(self, version: str, sha256: str, size: int, signature: str) -> int:
        _check_version(version)
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Invalid sha256")
        try:
            cur = self.conn.execute(
                "INSERT INTO releases (version, sha256, size, signature, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (version, sha256, size, signature, now_iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict(f"Release {version} already exists") from exc
        return int(cur.lastrowid)

    def get_release(self, version: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM releases WHERE version = ?", (version,)).fetchone()

    def list_releases(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM releases ORDER BY id DESC").fetchall()

    def list_channels(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM channels ORDER BY name").fetchall()

    def set_channel_version(self, channel: str, version: str | None) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"Unknown channel {channel!r}")
        if version is not None and self.get_release(version) is None:
            raise NotFound(f"Release {version} not found")
        self.conn.execute(
            "UPDATE channels SET desired_version = ? WHERE name = ?", (version, channel)
        )

    def set_player_channel(self, player_id: int, channel: str) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"Unknown channel {channel!r}")
        self.get_player(player_id)
        self.conn.execute("UPDATE players SET channel = ? WHERE id = ?", (channel, player_id))

    def set_player_version(self, player_id: int, version: str | None) -> None:
        """Per-player override of the channel's desired version (None = follow channel)."""
        self.get_player(player_id)
        if version is not None and self.get_release(version) is None:
            raise NotFound(f"Release {version} not found")
        self.conn.execute(
            "UPDATE players SET desired_version = ? WHERE id = ?", (version, player_id)
        )

    def clear_failed_version(self, player_id: int) -> None:
        self.get_player(player_id)
        self.conn.execute("UPDATE players SET failed_version = NULL WHERE id = ?", (player_id,))

    def target_version(self, player: sqlite3.Row) -> str | None:
        """The player's own version if set, else its channel's."""
        if player["desired_version"]:
            return player["desired_version"]
        row = self.conn.execute(
            "SELECT desired_version FROM channels WHERE name = ?", (player["channel"],)
        ).fetchone()
        return row["desired_version"] if row else None

    def effective_desired_version(self, player: sqlite3.Row) -> str | None:
        """What the heartbeat sends: None when the target already failed on this player
        (spec 6.2.7: no update/rollback loop until the desired version changes)."""
        target = self.target_version(player)
        if target is None or target == player["failed_version"]:
            return None
        return target

    def record_update_report(self, player_id: int, update: dict[str, Any]) -> None:
        if update.get("state") in FAILED_UPDATE_STATES and update.get("version"):
            version = str(update["version"])
            if VERSION_RE.fullmatch(version):
                self.conn.execute(
                    "UPDATE players SET failed_version = ? WHERE id = ?", (version, player_id)
                )


def _alert_filter(open_only: bool, user_id: int | None) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if open_only:
        clauses.append("a.resolved_at IS NULL")
    if user_id is not None:
        clauses.append("a.player_id IN (SELECT player_id FROM user_players WHERE user_id = ?)")
        params.append(user_id)
    return ("WHERE " + " AND ".join(clauses) if clauses else ""), tuple(params)


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 100:
        raise ValueError("Name must have between 1 and 100 characters")
    return name


def _check_dates(start_date: str | None, end_date: str | None) -> None:
    for value in (start_date, end_date):
        if value is None:
            continue
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"Invalid date {value!r}, expected YYYY-MM-DD") from exc
        if parsed.strftime("%Y-%m-%d") != value:
            raise ValueError(f"Invalid date {value!r}, expected YYYY-MM-DD")
    if start_date and end_date and start_date > end_date:
        raise ValueError("Start date must not be after end date")


def _check_duration(image_duration_s: int | None) -> None:
    if image_duration_s is not None and not (1 <= image_duration_s <= 86400):
        raise ValueError("Image duration must be between 1 and 86400 seconds")


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


def _check_version(version: str) -> None:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid version {version!r}, expected MAJOR.MINOR.PATCH")
