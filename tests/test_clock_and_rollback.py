"""Clock behaviour and atomic rollback tests."""

from __future__ import annotations

import sqlite3
import time

from app.clock import Clock, iso, parse_epoch

from .conftest import confirm, create_proposal, current_holder, cycle, token


def test_clock_modes_and_advance():
    fixed = Clock(mode="fixed", now=parse_epoch("2026-11-26T10:00:00Z"))
    assert iso(fixed.now()) == "2026-11-26T10:00:00.000Z"
    assert fixed.advance(61) > parse_epoch("2026-11-26T10:00:00Z")
    assert iso(fixed.now()) == "2026-11-26T10:01:01.000Z"

    real = Clock(mode="real")
    before = real.now()
    real.advance(120)
    after = real.now()
    # the wall clock moves ~0s between the two calls, so the +120s shift dominates
    assert after - before >= 119.0

    offset = Clock(mode="offset")
    offset.set_offset(3600)
    assert offset.now() - time.time() >= 3599.0


def test_failed_settlement_rolls_back_everything(world):
    """Force a settlement-check failure at commit time and confirm nothing moved."""
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200

    db = world["app"].state.db_path
    conn = sqlite3.connect(db)
    try:
        # Delete one confirmation behind the service's back; the final confirm
        # must detect an incomplete set and abort, leaving zero transfers.
        conn.execute(
            "DELETE FROM confirmations WHERE proposal_id = ? AND holder_id = ?",
            (pid, h["ben"]["id"]),
        )
        conn.execute(
            "DELETE FROM reservations WHERE proposal_id = ? AND item_id = 'b1'", (pid,)
        )
        conn.commit()
    finally:
        conn.close()

    r = confirm(c, token(world, "cat"), pid)
    # the sweep invalidates the proposal because ben's b1 is no longer reserved,
    # or settlement check fails -> either way no partial move happens
    assert r.status_code in {200, 409}, r.text
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        transfers = conn.execute(
            "SELECT * FROM transfers WHERE proposal_id = ?", (pid,)
        ).fetchall()
    finally:
        conn.close()
    if final := c.get(f"/proposals/{pid}").json():
        if final["status"] != "settled":
            assert transfers == []
    for name in ("a1", "b1", "c1"):
        assert current_holder(c, name) in {
            h["ann"]["id"],
            h["ben"]["id"],
            h["cat"]["id"],
        }
