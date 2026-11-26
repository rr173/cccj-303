"""SQLite access helpers.

Every state-changing operation -- and every read that may observe a deadline --
runs inside ``BEGIN IMMEDIATE``.  SQLite therefore provides a single
linearization point for the whole service: competing confirmations,
settlements, rejections and deadline expiries are ordered one at a time.

The database is deliberately small and normalised:

``holders``        identity + bearer token for each collector
``collectibles``   unique item id and the *current* holder
``proposals``      explicit cycles proposed by a participant
``participants``   position in the cycle, holder and the item they give away
``confirmations``  one row per participant confirmation (released rows kept)
``reservations``   the exclusive lock a confirmation places on an item
``transfers``      every ownership change applied by a settlement
``events``         append-only audit trail used to explain outcomes
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS holders (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    token       TEXT NOT NULL UNIQUE,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS collectibles (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    holder_id   TEXT NOT NULL REFERENCES holders(id),
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS proposals (
    id                TEXT PRIMARY KEY,
    status            TEXT NOT NULL
                      CHECK (status IN ('open','settled','rejected','expired','invalidated')),
    created_at        REAL NOT NULL,
    created_by        TEXT NOT NULL REFERENCES holders(id),
    expires_at        REAL NOT NULL,
    settled_at        REAL,
    closed_at         REAL,
    reason_code       TEXT,
    reason            TEXT,
    closed_by         TEXT,
    invalidated_by    TEXT
);

CREATE TABLE IF NOT EXISTS participants (
    proposal_id  TEXT NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    holder_id    TEXT NOT NULL REFERENCES holders(id),
    item_id      TEXT NOT NULL REFERENCES collectibles(id),
    PRIMARY KEY (proposal_id, position),
    UNIQUE (proposal_id, holder_id),
    UNIQUE (proposal_id, item_id)
);

CREATE TABLE IF NOT EXISTS confirmations (
    proposal_id    TEXT NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    holder_id      TEXT NOT NULL REFERENCES holders(id),
    item_id        TEXT NOT NULL REFERENCES collectibles(id),
    confirmed_at   REAL NOT NULL,
    released_at    REAL,
    release_reason TEXT,
    PRIMARY KEY (proposal_id, holder_id)
);

CREATE TABLE IF NOT EXISTS reservations (
    item_id      TEXT PRIMARY KEY REFERENCES collectibles(id),
    proposal_id  TEXT NOT NULL REFERENCES proposals(id),
    holder_id    TEXT NOT NULL REFERENCES holders(id),
    reserved_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS transfers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id      TEXT NOT NULL REFERENCES collectibles(id),
    from_holder  TEXT NOT NULL REFERENCES holders(id),
    to_holder    TEXT NOT NULL REFERENCES holders(id),
    proposal_id  TEXT NOT NULL REFERENCES proposals(id),
    at           REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           REAL NOT NULL,
    proposal_id  TEXT,
    kind         TEXT NOT NULL,
    actor        TEXT,
    data         TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
CREATE INDEX IF NOT EXISTS idx_proposals_expiry ON proposals(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_events_proposal ON events(proposal_id, id);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection tuned for a small multi-threaded local service."""
    conn = sqlite3.connect(
        str(path),
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def serialized_tx(path: str | Path):
    """Run a block as one immediate (write-locked) SQLite transaction."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
