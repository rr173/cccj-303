"""Atomicity, outcome explanation and race tests."""

from __future__ import annotations

import sqlite3
import threading

from .conftest import confirm, create_proposal, current_holder, cycle, holder_id, token


def transfers_for(db_path, proposal_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM transfers WHERE proposal_id = ? ORDER BY id", (proposal_id,)
            )
        ]
    finally:
        conn.close()


def test_settlement_is_all_or_nothing(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200
    assert transfers_for(world["app"].state.db_path, pid) == []

    # Reject before the last confirmation: nothing moves.
    assert c.post(f"/proposals/{pid}/reject", headers={"X-Holder-Token": token(world, "cat")}).status_code == 200
    assert transfers_for(world["app"].state.db_path, pid) == []
    assert current_holder(c, "a1") == h["ann"]["id"]

    # A fresh proposal settles all three at once.
    pid2 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    for name in ("ann", "ben", "cat"):
        assert confirm(c, token(world, name), pid2).status_code == 200
    transfers = transfers_for(world["app"].state.db_path, pid2)
    assert len(transfers) == 3
    assert {t["item_id"] for t in transfers} == {"a1", "b1", "c1"}


def test_stale_cycle_cannot_settle_after_external_holder_change(world):
    """If reality changes underneath an open proposal, the final confirmation
    must not settle it partially: the proposal is invalidated instead."""
    import sqlite3

    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200

    # Simulate an out-of-band change to the database (e.g. a manual correction).
    conn = sqlite3.connect(world["app"].state.db_path)
    conn.execute("UPDATE collectibles SET holder_id = ? WHERE id = 'b1'", (h["eve"]["id"],))
    conn.commit()
    conn.close()

    r = confirm(c, token(world, "cat"), pid)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_CLOSED"
    assert err["proposal"]["status"] == "invalidated"
    assert err["proposal"]["outcome"]["code"] == "HOLDER_MISMATCH"
    assert transfers_for(world["app"].state.db_path, pid) == []
    assert current_holder(c, "a1") == h["ann"]["id"]
    assert current_holder(c, "c1") == h["cat"]["id"]


def test_final_settlement_race_with_rejection_explains_outcome(world):
    """Race the last confirmation against a rejection.

    Whichever transaction wins, the final read must state the status, the
    reason and the resulting holders -- and the result must match reality:
    either all three items moved, or none did.
    """
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def do_confirm():
        barrier.wait()
        r = confirm(c, token(world, "cat"), pid)
        with lock:
            results.append(("confirm", r.status_code, r.json()))

    def do_reject():
        barrier.wait()
        r = c.post(f"/proposals/{pid}/reject", headers={"X-Holder-Token": token(world, "cat")})
        with lock:
            results.append(("reject", r.status_code, r.json()))

    threads = [threading.Thread(target=do_confirm), threading.Thread(target=do_reject)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = c.get(f"/proposals/{pid}").json()
    assert final["status"] in {"settled", "rejected"}
    assert final["outcome"]["code"] in {"ALL_CONFIRMED", "REJECTED_BY_PARTICIPANT"}
    assert final["outcome"]["message"]
    assert final["outcome"]["decided_at"]
    assert len(final["outcome"]["final_holders"]) == 3
    transfers = transfers_for(world["app"].state.db_path, pid)
    if final["status"] == "settled":
        assert len(transfers) == 3
        for entry in final["outcome"]["final_holders"]:
            assert current_holder(c, entry["item_id"]) == entry["holder_id"]
    else:
        assert transfers == []
        for entry in final["outcome"]["final_holders"]:
            # an item id maps back to a holder id; verify with the item view
            assert c.get(f"/collectibles/{entry['item_id']}").json()["holder"]["id"] == (
                entry["holder_id"]
            )
    # every losing request was told exactly why
    for _name, status, body in results:
        if status != 200:
            assert status == 409
            assert body["error"]["code"] == "PROPOSAL_CLOSED"
            assert body["error"]["proposal"]["status"] == final["status"]
            assert body["error"]["proposal"]["outcome"]["code"] == final["outcome"]["code"]


def test_no_automatic_matching_or_payment_endpoints_exist(world):
    c = world["client"]
    for method, path in [
        ("post", "/proposals/auto"),
        ("post", "/payments"),
        ("post", "/valuations"),
        ("post", "/match"),
    ]:
        r = getattr(c, method)(path)
        assert r.status_code in {404, 405}, (path, r.status_code)
