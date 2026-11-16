-- Dashboard users with two roles (spec 3.3). Operators see only their players.

CREATE TABLE users (
    id            INTEGER PRIMARY KEY,
    username      TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL CHECK (role IN ('admin', 'operator')),
    disabled      INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    session_epoch INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL
);

CREATE TABLE user_players (
    user_id   INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players (id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, player_id)
);

CREATE INDEX user_players_by_player ON user_players (player_id);

-- NULL owner: the playlist belongs to the admins.
ALTER TABLE playlists ADD COLUMN owner_user_id INTEGER REFERENCES users (id) ON DELETE SET NULL;

CREATE INDEX playlists_by_owner ON playlists (owner_user_id);
