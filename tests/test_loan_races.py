"""Linearization tests for touring loans.

Every state-changing request runs in a ``BEGIN IMMEDIATE`` transaction, so
competing acceptances, recalls, deadline sweeps and swap settlements must be
serialized into one total order.  These tests exercise real multi-threaded
races and then verify the physical invariants directly in SQLite:

* no two members ever end up holding the same physical item;
* one custody period produces at most one accepted handoff;
* return obligations never disappear early (recall / expiry freeze, not close);
* void / expired requests can never become effective afterwards.
"""

from __future__ import annotations

import sqlite3
import threading

from .conftest import (
    accept_offer,
    accept_return,
    confirm,
    create_proposal,
    current_holder,
    cycle,
    loan_chain,
    offer_loan,
    recall,
    request_return,
    token,
)


def _invariants(db_path: str, item_id: str) -> None:
    """Check loan-chain invariants directly against the SQLite file."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        loans = conn.execute(
            "SELECT * FROM loans WHERE item_id = ? ORDER BY seq", (item_id,)
        ).fetchall()
        active = [l for l in loans if l["returned_at"] is None]

        # sequence numbers are unique and active segments form the root prefix
        seqs = [l["seq"] for l in loans]
        assert len(seqs) == len(set(seqs)), "duplicate loan seq"
        if active:
            assert [l["seq"] for l in active] == list(range(len(active))), (
                "active loans must be the root prefix"
            )
            for child, parent in zip(active[1:], active[:-1]):
                assert child["parent_loan_id"] == parent["id"]
                assert child["lender_id"] == parent["borrower_id"]
                # every re-loan deadline is no later than its parent's
                assert child["due_at"] <= parent["due_at"]
            custodians = {l["borrower_id"] for l in active}
            assert len(custodians) == len(active), "borrower repeats in active chain"

        # at most one accepted offer per custody period (hard index + data check)
        rows = conn.execute(
            "SELECT custody_loan_id, COUNT(*) AS c FROM loan_offers "
            "WHERE item_id = ? AND status = 'accepted' GROUP BY custody_loan_id",
            (item_id,),
        ).fetchall()
        assert all(r["c"] == 1 for r in rows), "multiple accepted handoffs in one period"

        # every accepted offer points at a real loan and every loan came from one
        accepted = conn.execute(
            "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'accepted'",
            (item_id,),
        ).fetchall()
        loan_ids = {l["id"] for l in loans}
        assert all(o["accepted_loan_id"] in loan_ids for o in accepted)
        assert len(accepted) == len(loans)

        # at most one live return request per segment, and only for active loans
        pending = conn.execute(
            "SELECT loan_id, COUNT(*) AS c FROM loan_return_requests "
            "WHERE item_id = ? AND status = 'pending' GROUP BY loan_id",
            (item_id,),
        ).fetchall()
        assert all(r["c"] == 1 for r in pending)
        for r in pending:
            seg = next(l for l in loans if l["id"] == r["loan_id"])
            assert seg["returned_at"] is None

        # completed returns match their returned loans one-to-one
        completed = conn.execute(
            "SELECT loan_id FROM loan_return_requests "
            "WHERE item_id = ? AND status = 'completed'",
            (item_id,),
        ).fetchall()
        returned = [l["id"] for l in loans if l["returned_at"] is not None]
        assert sorted(r["loan_id"] for r in completed) == sorted(returned)
    finally:
        conn.close()


def _race(callables):
    """Run callables behind a barrier so they contend on the write lock."""
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(len(callables))

    def worker(fn):
        barrier.wait()
        r = fn()
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(fn,)) for fn in callables]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _settle_a1_to_dan(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        ttl_seconds=3600,
    ).json()["id"]
    last = None
    for name in ("ann", "cat", "dan"):
        last = confirm(c, token(world, name), pid)
    return last


def test_concurrent_sibling_acceptances_give_one_custodian(world):
    c = world["client"]
    h = world["holders"]
    o1 = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600).json()
    o2 = offer_loan(c, token(world, "ann"), "a1", h["cat"]["id"], ttl_seconds=3600).json()
    o3 = offer_loan(c, token(world, "ann"), "a1", h["dan"]["id"], ttl_seconds=3600).json()

    results = _race([
        lambda: accept_offer(c, token(world, "ben"), o1["id"]),
        lambda: accept_offer(c, token(world, "cat"), o2["id"]),
        lambda: accept_offer(c, token(world, "dan"), o3["id"]),
    ])
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 409, 409], statuses

    chain = loan_chain(c, "a1")
    assert chain["obligation_count"] == 1
    assert chain["custodian"]["id"] in {
        h["ben"]["id"], h["cat"]["id"], h["dan"]["id"]
    }
    for r in results:
        if r.status_code != 200:
            assert r.json()["error"]["code"] == "OFFER_CLOSED"
    # losing offers are terminal; they can never be accepted later
    for oid in (o1["id"], o2["id"], o3["id"]):
        assert accept_offer(c, token(world, "eve"), oid).status_code in {403, 409}
    _invariants(world["app"].state.db_path, "a1")


def test_concurrent_accept_and_recall_linearizes_with_one_outcome(world):
    c = world["client"]
    h = world["holders"]
    o = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600).json()
    loan = accept_offer(c, token(world, "ben"), o["id"]).json()

    # ben has a pending downstream offer while ann recalls the root segment.
    d = offer_loan(c, token(world, "ben"), "a1", h["cat"]["id"], ttl_seconds=1800).json()
    results = _race([
        lambda: accept_offer(c, token(world, "cat"), d["id"]),
        lambda: recall(c, token(world, "ann"), loan["id"]),
    ])
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 200] or codes == [200, 409], codes

    chain = loan_chain(c, "a1")
    assert chain["frozen"] is True  # the recall always eventually lands
    if any(r.status_code == 409 for r in results):
        # recall first: the downstream offer is terminal; cat never held it
        assert chain["custodian"]["id"] == h["ben"]["id"]
        assert chain["obligation_count"] == 1
        assert accept_offer(c, token(world, "cat"), d["id"]).status_code == 409
    else:
        # acceptance first: cat became custodian, then the recall froze subtree
        assert chain["custodian"]["id"] == h["cat"]["id"]
        assert chain["obligation_count"] == 2
        r = offer_loan(c, token(world, "cat"), "a1", h["eve"]["id"], ttl_seconds=10)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "LOAN_CHAIN_FROZEN"

    # recall never removes responsibility: every segment still unwinds by return
    chain = loan_chain(c, "a1")
    while chain["obligations"]:
        seg = chain["obligations"][-1]
        custodian_name = next(
            n for n, v in world["holders"].items()
            if v["id"] == seg["borrower"]["id"]
        )
        receiver_name = next(
            n for n, v in world["holders"].items()
            if v["id"] == seg["return_receiver"]["id"]
        )
        rr = request_return(c, token(world, custodian_name), seg["id"])
        assert rr.status_code == 201, rr.text
        done = accept_return(c, token(world, receiver_name), rr.json()["id"])
        assert done.status_code == 200
        chain = done.json()
    assert chain["on_loan"] is False
    _invariants(world["app"].state.db_path, "a1")


def test_accept_after_deadline_never_wins_even_against_tick(world):
    c = world["client"]
    h = world["holders"]
    o = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=60).json()

    world["clock"].advance(61)  # deadline now in the past
    results = _race([
        lambda: accept_offer(c, token(world, "ben"), o["id"]),
        lambda: c.post("/tick"),
    ])
    accept_result = next(
        r for r in results if hasattr(r, "request") and "accept" in r.request.url.path
    )
    assert accept_result.status_code == 409
    assert accept_result.json()["error"]["code"] in {"OFFER_CLOSED", "OFFER_EXPIRED"}

    chain = loan_chain(c, "a1")
    assert chain["on_loan"] is False
    assert chain["custodian"]["id"] == h["ann"]["id"]
    # the request can never come back to life
    assert accept_offer(c, token(world, "ben"), o["id"]).status_code == 409
    _invariants(world["app"].state.db_path, "a1")


def test_downstream_accept_races_with_ownership_settlement(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    lend("ann", "ben", 7200)
    lend("ben", "cat", 3600)
    downstream = offer_loan(
        c, token(world, "cat"), "a1", h["eve"]["id"], ttl_seconds=1800
    ).json()

    results = _race([
        lambda: accept_offer(c, token(world, "eve"), downstream["id"]),
        lambda: _settle_a1_to_dan(world),
    ])
    accept_result = next(
        r for r in results if r is not None and "accept" in r.request.url.path
    )
    assert accept_result.status_code == 200, results

    chain = loan_chain(c, "a1")
    # the valid downstream handoff survives the ownership change in either order
    assert chain["custodian"]["id"] == h["eve"]["id"]
    assert chain["owner"]["id"] == h["dan"]["id"]
    assert chain["obligation_count"] == 3
    assert current_holder(c, "a1") == h["dan"]["id"]  # ownership, not custody
    _invariants(world["app"].state.db_path, "a1")


def test_root_offer_accept_races_with_idle_item_settlement(world):
    c = world["client"]
    h = world["holders"]
    o = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600).json()

    results = _race([
        lambda: accept_offer(c, token(world, "ben"), o["id"]),
        lambda: _settle_a1_to_dan(world),
    ])
    accept_result = next(
        r for r in results if r is not None and "accept" in r.request.url.path
    )
    chain = loan_chain(c, "a1")

    if accept_result.status_code == 200:
        # acceptance first: the loan exists; settlement then moved ownership only
        assert chain["on_loan"] is True
        assert chain["custodian"]["id"] == h["ben"]["id"]
        assert chain["owner"]["id"] == h["dan"]["id"]
        assert chain["obligation_count"] == 1
    else:
        # settlement first: owner-level offer void, no loan, new owner holds it
        assert accept_result.json()["error"]["code"] == "OFFER_CLOSED"
        assert chain["on_loan"] is False
        assert chain["custodian"]["id"] == h["dan"]["id"]
        assert chain["owner"]["id"] == h["dan"]["id"]
    assert accept_offer(c, token(world, "ben"), o["id"]).status_code == 409
    _invariants(world["app"].state.db_path, "a1")


def test_concurrent_return_acceptance_completes_one_segment_once(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    l1 = lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)
    rr = request_return(c, token(world, "cat"), l2["id"])
    assert rr.status_code == 201
    req_id = rr.json()["id"]

    results = _race([
        lambda: accept_return(c, token(world, "ben"), req_id),
        lambda: accept_return(c, token(world, "ben"), req_id),
    ])
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 409], statuses

    chain = loan_chain(c, "a1")
    # exactly one segment closed; the root obligation remains
    assert chain["obligation_count"] == 1
    assert chain["obligations"][0]["id"] == l1["id"]
    assert chain["custodian"]["id"] == h["ben"]["id"]
    _invariants(world["app"].state.db_path, "a1")
