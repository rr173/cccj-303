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

Touring loans (借展) live in three extra tables:

``loans``                  one row per *effective* handoff: the root loan and
                           every accepted re-loan forms a parent-linked chain
``loan_offers``            loan / re-loan invitations and their terminal state
                           (pending / accepted / expired / void)
``loan_return_requests``   one pending return handoff per outstanding segment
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
    created_at  REAL NOT NULL,
    -- Duplicate-profile merging.  A merged-away account keeps its id (so
    -- historical rows stay readable) but loses its token and cannot take part
    -- in new business.  ``merged_into`` points at the account that absorbed
    -- it; chains are followed so an old id always resolves to the account that
    -- is still active today.
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','merged')),
    merged_into TEXT REFERENCES holders(id),
    merged_at   REAL
);

-- One row per merge, append-only.  ``merged_holder_id`` is UNIQUE: an account
-- can be merged away exactly once, which also makes the resolution graph a
-- forest that can never contain a cycle.
CREATE TABLE IF NOT EXISTS holder_merges (
    id               TEXT PRIMARY KEY,
    keep_holder_id   TEXT NOT NULL REFERENCES holders(id),
    merged_holder_id TEXT NOT NULL UNIQUE REFERENCES holders(id),
    merged_at        REAL NOT NULL,
    actor            TEXT REFERENCES holders(id),
    details          TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_holder_merges_keep ON holder_merges(keep_holder_id);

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

-- ---------------------------------------------------------------------------
-- Touring loans (借展).  A loan row is created only when an offer is actually
-- accepted, i.e. when the physical item changes custodian.  Ownership
-- (collectibles.holder_id) is deliberately never changed by a loan.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS loans (
    id               TEXT PRIMARY KEY,
    item_id          TEXT NOT NULL REFERENCES collectibles(id),
    seq              INTEGER NOT NULL,
    parent_loan_id   TEXT REFERENCES loans(id),
    -- Snapshot of the parties at handoff time.  The root lender's rights
    -- (recall / receive the final return) follow *current* ownership, so for
    -- the root loan they are always resolved from collectibles.holder_id.
    lender_id        TEXT NOT NULL REFERENCES holders(id),
    borrower_id      TEXT NOT NULL REFERENCES holders(id),
    created_at       REAL NOT NULL,
    due_at           REAL NOT NULL,
    returned_at      REAL,
    recalled_at      REAL,
    -- The custody period (loan whose borrower held the item) during which
    -- this handoff was created.  NULL for the root loan, whose period starts
    -- while the owner still holds the item.
    custody_loan_id  TEXT REFERENCES loans(id),
    -- How this segment was closed: a physical HANDOFF, or SAME_ACCOUNT_AFTER_MERGE
    -- when a merge made borrower and return receiver the same account.
    return_kind      TEXT,
    -- Guarantee points agreed in the offer and frozen on acceptance; zero for
    -- pre-feature rows (and whenever no guarantee was negotiated).
    guarantee_amount INTEGER NOT NULL DEFAULT 0 CHECK (guarantee_amount >= 0)
);

-- At most one outstanding (unreturned) loan per sequence position per item.
-- Together with the accepted-offer partial index below this is the hard
-- database-level guarantee that one custody period can produce at most one
-- successful handoff.
CREATE UNIQUE INDEX IF NOT EXISTS uq_loans_item_seq_open
    ON loans(item_id, seq) WHERE returned_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_loans_item ON loans(item_id, seq);
CREATE INDEX IF NOT EXISTS idx_loans_parent ON loans(parent_loan_id);
CREATE INDEX IF NOT EXISTS idx_loans_custody ON loans(custody_loan_id);

CREATE TABLE IF NOT EXISTS loan_offers (
    id               TEXT PRIMARY KEY,
    item_id          TEXT NOT NULL REFERENCES collectibles(id),
    from_holder_id   TEXT NOT NULL REFERENCES holders(id),
    to_holder_id     TEXT NOT NULL REFERENCES holders(id),
    -- Loan this offer belongs to as the *next* segment (NULL for the root).
    parent_loan_id   TEXT REFERENCES loans(id),
    -- The custody period in which the offer was made; its acceptance can only
    -- succeed while that same custodian still holds the physical item.
    custody_loan_id  TEXT REFERENCES loans(id),
    status           TEXT NOT NULL
                     CHECK (status IN ('pending','accepted','expired','void')),
    created_at       REAL NOT NULL,
    expires_at       REAL NOT NULL,
    responded_at     REAL,
    -- The loan produced when this offer was accepted.
    accepted_loan_id TEXT REFERENCES loans(id),
    void_reason      TEXT,
    -- Guarantee points the borrower freezes on acceptance.  Defaults to zero;
    -- databases created before the feature migrate the column in with zero.
    guarantee_amount INTEGER NOT NULL DEFAULT 0 CHECK (guarantee_amount >= 0),
    CHECK (status <> 'accepted' OR accepted_loan_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_loan_offers_item ON loan_offers(item_id, id);
CREATE INDEX IF NOT EXISTS idx_loan_offers_status ON loan_offers(status, expires_at);
-- Only one pending offer may target a given member within one custody period.
CREATE UNIQUE INDEX IF NOT EXISTS uq_offer_pending_target
    ON loan_offers(item_id, custody_loan_id, to_holder_id)
    WHERE status = 'pending';
-- Hard backstop for "one accepted handoff per custody period".
CREATE UNIQUE INDEX IF NOT EXISTS uq_offer_accepted_per_custody
    ON loan_offers(item_id, custody_loan_id)
    WHERE status = 'accepted';

CREATE TABLE IF NOT EXISTS loan_return_requests (
    id            TEXT PRIMARY KEY,
    loan_id       TEXT NOT NULL REFERENCES loans(id),
    item_id       TEXT NOT NULL REFERENCES collectibles(id),
    -- Snapshot of who may receive the return.  For the root loan this is the
    -- owner at request time; a swap settlement voids the row when ownership
    -- moves before the return is physically accepted.
    to_holder_id  TEXT NOT NULL REFERENCES holders(id),
    requested_by  TEXT NOT NULL REFERENCES holders(id),
    status        TEXT NOT NULL
                  CHECK (status IN ('pending','completed','void')),
    created_at    REAL NOT NULL,
    completed_at  REAL,
    -- ACCOUNT when the receiver is (after a merge) the same account as the
    -- custodian; the segment closes without a physical handoff and no item
    -- crosses between accounts.
    completion_kind TEXT,
    void_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_return_requests_loan ON loan_return_requests(loan_id, id);
-- At most one live return request per segment.
CREATE UNIQUE INDEX IF NOT EXISTS uq_return_pending_per_loan
    ON loan_return_requests(loan_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_return_requests_status
    ON loan_return_requests(status);

-- ---------------------------------------------------------------------------
-- Guarantee points (担保积分).  Points are internal, group-only scrip: there
-- is deliberately no payment, purchase or cash-out path.  Trustees grant
-- points with an idempotent client reference; accepting a loan offer freezes
-- the agreed guarantee out of the borrower's available balance; the freeze
-- lasts until the 48-hour claim window lapses or a trustee settles a claim.
--
-- The ledger is append-only.  Merge never rewrites rows: an entry names the
-- account that was active when it was written, and balances fold merged
-- profiles together through the holders.resolution chain, exactly like
-- ownership and custody do.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trustees (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    token       TEXT NOT NULL UNIQUE,
    created_at  REAL NOT NULL,
    -- NULL for the bootstrap trustee (created before any trustee existed).
    created_by  TEXT REFERENCES trustees(id)
);

CREATE TABLE IF NOT EXISTS point_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          REAL NOT NULL,
    -- Effective account owning the entry; merged-away profiles keep their own
    -- historical rows and fold into the survivor via resolution.
    account_id  TEXT NOT NULL REFERENCES holders(id),
    kind        TEXT NOT NULL
                CHECK (kind IN ('grant','freeze','release','payout','refund')),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    -- 'grant' rows carry the trustee's client reference; escrow-driven rows
    -- carry ref_kind = 'escrow' and the escrow id.
    ref_kind    TEXT,
    ref_id      TEXT,
    detail      TEXT NOT NULL DEFAULT '{}'
);

-- A grant reference settles exactly once, globally.
CREATE UNIQUE INDEX IF NOT EXISTS uq_point_grant_ref
    ON point_ledger(ref_id) WHERE kind = 'grant';
-- Hard backstop: one freeze / release / payout / refund entry per escrow each,
-- so no interleaving can ever double-freeze or double-pay.
CREATE UNIQUE INDEX IF NOT EXISTS uq_point_escrow_entry
    ON point_ledger(ref_id, kind) WHERE ref_kind = 'escrow';
CREATE INDEX IF NOT EXISTS idx_point_ledger_account ON point_ledger(account_id, id);

-- One frozen guarantee per loan segment.  The row is created only when the
-- accepted guarantee amount is positive; a zero guarantee needs no escrow.
CREATE TABLE IF NOT EXISTS point_escrows (
    id                 TEXT PRIMARY KEY,
    loan_id            TEXT NOT NULL UNIQUE REFERENCES loans(id),
    item_id            TEXT NOT NULL REFERENCES collectibles(id),
    amount             INTEGER NOT NULL CHECK (amount > 0),
    -- Snapshot parties.  ``borrower_id`` is the segment borrower whose points
    -- are frozen; ``return_receiver_id`` is the person who physically receives
    -- the return and therefore owns the claim right (set at return time,
    -- because root-loan receivers follow ownership and may change beforehand).
    borrower_id        TEXT NOT NULL REFERENCES holders(id),
    return_receiver_id TEXT REFERENCES holders(id),
    status             TEXT NOT NULL
                       CHECK (status IN ('frozen','released','resolved')),
    frozen_at          REAL NOT NULL,
    returned_at        REAL,
    claim_deadline     REAL,
    released_at        REAL,
    resolved_at        REAL,
    release_reason     TEXT
);

CREATE INDEX IF NOT EXISTS idx_escrows_status ON point_escrows(status, claim_deadline);
CREATE INDEX IF NOT EXISTS idx_escrows_borrower ON point_escrows(borrower_id);

CREATE TABLE IF NOT EXISTS loan_claims (
    id              TEXT PRIMARY KEY,
    escrow_id       TEXT NOT NULL UNIQUE REFERENCES point_escrows(id),
    loan_id         TEXT NOT NULL REFERENCES loans(id),
    -- Snapshot of the return receiver who filed; rights resolve through merges.
    claimant_id     TEXT NOT NULL REFERENCES holders(id),
    amount          INTEGER NOT NULL CHECK (amount > 0),
    description     TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('open','approved','rejected')),
    created_at      REAL NOT NULL,
    decided_at      REAL,
    decided_by      TEXT REFERENCES trustees(id),
    approved_amount INTEGER,
    decision_note   TEXT
);

CREATE INDEX IF NOT EXISTS idx_claims_status ON loan_claims(status);
CREATE INDEX IF NOT EXISTS idx_claims_loan ON loan_claims(loan_id);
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
        _migrate_holder_merge_columns(conn)
        _migrate_guarantee_columns(conn)
    finally:
        conn.close()


def _migrate_holder_merge_columns(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the merge-aware schema."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(holders)")}
    if "status" not in cols:
        conn.execute(
            "ALTER TABLE holders ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
        )
    if "merged_into" not in cols:
        conn.execute("ALTER TABLE holders ADD COLUMN merged_into TEXT")
    if "merged_at" not in cols:
        conn.execute("ALTER TABLE holders ADD COLUMN merged_at REAL")
    loan_cols = {r["name"] for r in conn.execute("PRAGMA table_info(loans)")}
    if "return_kind" not in loan_cols:
        conn.execute("ALTER TABLE loans ADD COLUMN return_kind TEXT")
    rr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(loan_return_requests)")}
    if "completion_kind" not in rr_cols:
        conn.execute("ALTER TABLE loan_return_requests ADD COLUMN completion_kind TEXT")


def _migrate_guarantee_columns(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the guarantee-points schema.

    Existing offers and loan segments default to a zero guarantee, exactly as
    the feature spec requires for records created before it existed.
    """
    offer_cols = {r["name"] for r in conn.execute("PRAGMA table_info(loan_offers)")}
    if "guarantee_amount" not in offer_cols:
        conn.execute(
            "ALTER TABLE loan_offers ADD COLUMN guarantee_amount "
            "INTEGER NOT NULL DEFAULT 0"
        )
    loan_cols = {r["name"] for r in conn.execute("PRAGMA table_info(loans)")}
    if "guarantee_amount" not in loan_cols:
        conn.execute(
            "ALTER TABLE loans ADD COLUMN guarantee_amount "
            "INTEGER NOT NULL DEFAULT 0"
        )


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
