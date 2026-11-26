"""Touring-loan (巡回借展) domain rules.

The ``world`` fixture starts at the fixed clock T0 with holders
ann/ben/cat/dan/eve/zed and items a1 (ann), b1 (ben), c1 (cat), d1 (dan),
e1 (eve).  Most scenarios lend ann's item ``a1``.
"""

from __future__ import annotations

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


# --------------------------------------------------------------------------- #
# Happy path: root loan, views, segment-by-segment return
# --------------------------------------------------------------------------- #


def test_root_loan_acceptance_moves_custody_but_not_ownership(world):
    c = world["client"]
    h = world["holders"]

    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600)
    assert r.status_code == 201, r.text
    offer = r.json()
    assert offer["status"] == "pending"
    assert offer["kind"] == "loan"
    assert offer["parent_loan_id"] is None

    # only the named recipient may accept
    r = accept_offer(c, token(world, "zed"), offer["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_OFFER_RECIPIENT"

    r = accept_offer(c, token(world, "ben"), offer["id"])
    assert r.status_code == 200, r.text
    loan = r.json()
    assert loan["is_root"] is True
    assert loan["status"] == "active"
    assert loan["borrower"]["id"] == h["ben"]["id"]
    assert loan["lender"]["id"] == h["ann"]["id"]

    item = c.get("/collectibles/a1").json()
    # ownership is untouched; custody moved
    assert item["holder"]["id"] == h["ann"]["id"]
    assert item["owner"]["id"] == h["ann"]["id"]
    assert item["custodian"]["id"] == h["ben"]["id"]
    assert item["on_loan"] is True
    assert item["loan"]["segment_count"] == 1

    chain = loan_chain(c, "a1")
    assert chain["on_loan"] is True
    assert chain["owner"]["id"] == h["ann"]["id"]
    assert chain["custodian"]["id"] == h["ben"]["id"]
    assert chain["obligation_count"] == 1
    nxt = chain["next_handoff"]
    assert nxt["type"] == "return"
    assert nxt["from_holder"]["id"] == h["ben"]["id"]
    assert nxt["to_holder"]["id"] == h["ann"]["id"]
    assert nxt["return_request_pending"] is False

    # return: custodian requests, receiver personally accepts
    r = request_return(c, token(world, "ben"), loan["id"])
    assert r.status_code == 201, r.text
    rr = r.json()
    assert rr["to_holder_id"] == h["ann"]["id"]

    r = accept_return(c, token(world, "zed"), rr["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_RETURN_RECEIVER"

    r = accept_return(c, token(world, "ann"), rr["id"])
    assert r.status_code == 200, r.text
    chain = r.json()
    assert chain["on_loan"] is False
    assert chain["obligation_count"] == 0
    assert chain["next_handoff"] is None
    assert chain["custodian"]["id"] == h["ann"]["id"]
    assert current_holder(c, "a1") == h["ann"]["id"]  # owner never changed


def test_reloan_chain_obligations_and_next_handoff_unwind(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        r = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl)
        assert r.status_code == 201, r.text
        r = accept_offer(c, token(world, to), r.json()["id"])
        assert r.status_code == 200, r.text
        return r.json()

    l1 = lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)
    l3 = lend("cat", "dan", 900)

    chain = loan_chain(c, "a1")
    assert [o["borrower"]["id"] for o in chain["obligations"]] == [
        h["ben"]["id"], h["cat"]["id"], h["dan"]["id"]
    ]
    assert chain["custodian"]["id"] == h["dan"]["id"]
    nxt = chain["next_handoff"]
    assert nxt["to_holder"]["id"] == h["cat"]["id"]
    assert nxt["loan_id"] == l3["id"]

    # re-loan deadline must not be later than the parent segment's
    r = offer_loan(c, token(world, "dan"), "a1", h["eve"]["id"], ttl_seconds=9999)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "DEADLINE_EXCEEDS_PARENT"

    # only the latest segment can be returned
    r = request_return(c, token(world, "ben"), l1["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_LATEST_LOAN"

    def give_back(custodian, receiver, loan_id):
        rr = request_return(c, token(world, custodian), loan_id)
        assert rr.status_code == 201, rr.text
        r = accept_return(c, token(world, receiver), rr.json()["id"])
        assert r.status_code == 200, r.text
        return r.json()

    chain = give_back("dan", "cat", l3["id"])
    assert chain["obligation_count"] == 2
    assert chain["custodian"]["id"] == h["cat"]["id"]
    assert chain["next_handoff"]["to_holder"]["id"] == h["ben"]["id"]

    chain = give_back("cat", "ben", l2["id"])
    assert chain["obligation_count"] == 1
    assert chain["custodian"]["id"] == h["ben"]["id"]
    assert chain["next_handoff"]["to_holder"]["id"] == h["ann"]["id"]

    chain = give_back("ben", "ann", l1["id"])
    assert chain["obligation_count"] == 0
    assert chain["on_loan"] is False
    assert chain["custodian"]["id"] == h["ann"]["id"] == chain["owner"]["id"]


# --------------------------------------------------------------------------- #
# Who may lend; borrower uniqueness; owner may borrow back
# --------------------------------------------------------------------------- #


def test_only_custodian_may_offer_and_borrower_cannot_reenter_chain(world):
    c = world["client"]
    h = world["holders"]

    # a non-holder of the item cannot start a root loan
    r = offer_loan(c, token(world, "ben"), "a1", h["cat"]["id"], ttl_seconds=60)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_CUSTODIAN"

    r = offer_loan(c, token(world, "ann"), "a1", h["ann"]["id"], ttl_seconds=60)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "CANNOT_LEND_TO_SELF"

    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600)
    assert r.status_code == 201
    accept_offer(c, token(world, "ben"), r.json()["id"])

    # while ben holds it, cat cannot initiate a re-loan
    r = offer_loan(c, token(world, "cat"), "a1", h["dan"]["id"], ttl_seconds=60)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_CUSTODIAN"

    r = offer_loan(c, token(world, "ben"), "a1", h["cat"]["id"], ttl_seconds=1800)
    assert r.status_code == 201
    accept_offer(c, token(world, "cat"), r.json()["id"])

    # ben already borrowed in this chain: cannot become borrower again
    r = offer_loan(c, token(world, "cat"), "a1", h["ben"]["id"], ttl_seconds=60)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BORROWER_ALREADY_IN_CHAIN"

    # the owner (ann) has not been a *borrower* in this chain, so the literal
    # rule allows the item to be lent back to them
    r = offer_loan(c, token(world, "cat"), "a1", h["ann"]["id"], ttl_seconds=60)
    assert r.status_code == 201, r.text
    r = accept_offer(c, token(world, "ann"), r.json()["id"])
    assert r.status_code == 200
    chain = loan_chain(c, "a1")
    assert chain["custodian"]["id"] == h["ann"]["id"]  # owner physically holds again
    assert chain["on_loan"] is True  # obligations are still outstanding
    assert chain["next_handoff"]["to_holder"]["id"] == h["cat"]["id"]


# --------------------------------------------------------------------------- #
# Multiple invitations, one successful handoff per custody period
# --------------------------------------------------------------------------- #


def test_sibling_offers_die_on_acceptance_and_never_revive(world):
    c = world["client"]
    h = world["holders"]

    r1 = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600)
    r2 = offer_loan(c, token(world, "ann"), "a1", h["cat"]["id"], ttl_seconds=3600)
    assert r1.status_code == r2.status_code == 201
    ben_offer, cat_offer = r1.json()["id"], r2.json()["id"]

    # a second pending invitation to the same member in one period is rejected
    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=10)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "OFFER_ALREADY_PENDING"

    accept_offer(c, token(world, "ben"), ben_offer)

    r = accept_offer(c, token(world, "cat"), cat_offer)
    assert r.status_code == 409
    body = r.json()["error"]
    assert body["code"] == "OFFER_CLOSED"
    assert body["offer"]["status"] == "void"
    assert body["offer"]["void_reason"] == "SUPERSEDED_BY_HANDOFF"

    # exactly one handoff happened
    chain = loan_chain(c, "a1")
    assert chain["obligation_count"] == 1
    assert chain["custodian"]["id"] == h["ben"]["id"]

    # return the item to ann; even though ann holds it again, the old offer to
    # cat is permanently dead and cannot be accepted now
    loan = chain["obligations"][0]["id"]
    rr = request_return(c, token(world, "ben"), loan).json()
    accept_return(c, token(world, "ann"), rr["id"])
    r = accept_offer(c, token(world, "cat"), cat_offer)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "OFFER_CLOSED"

    # a fresh invitation in the new custody period works
    r = offer_loan(c, token(world, "ann"), "a1", h["cat"]["id"], ttl_seconds=60)
    assert r.status_code == 201, r.text


# --------------------------------------------------------------------------- #
# Deadlines: offer expiry, overdue freeze (no automatic return)
# --------------------------------------------------------------------------- #


def test_unaccepted_offer_expires_and_overdue_loan_freezes_new_lending(world):
    c = world["client"]
    h = world["holders"]
    clock = world["clock"]

    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=60)
    offer = r.json()
    clock.advance(60)  # deadline reached

    tick = c.post("/tick").json()
    assert offer["id"] in tick["loan_offers_expired"]

    r = accept_offer(c, token(world, "ben"), offer["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "OFFER_CLOSED"
    assert c.get("/loans/offers", params={"item_id": "a1"}).json()[0]["status"] == "expired"

    # a new offer within a fresh period makes a real loan
    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=120)
    offer2 = r.json()
    loan = accept_offer(c, token(world, "ben"), offer2["id"]).json()

    # ben invites cat before the loan deadline passes
    r = offer_loan(c, token(world, "ben"), "a1", h["cat"]["id"], ttl_seconds=60)
    assert r.status_code == 201
    downstream = r.json()

    clock.advance(120)  # the root loan is now overdue; item does NOT auto-return
    c.post("/tick")
    chain = loan_chain(c, "a1")
    assert chain["on_loan"] is True
    assert chain["custodian"]["id"] == h["ben"]["id"]
    assert chain["frozen"] is True
    assert chain["obligations"][0]["overdue"] is True

    # pending downstream offer is dead; new offers are refused
    r = accept_offer(c, token(world, "cat"), downstream["id"])
    assert r.status_code == 409
    r = offer_loan(c, token(world, "ben"), "a1", h["eve"]["id"], ttl_seconds=10)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "LOAN_CHAIN_FROZEN"

    # returning remains possible despite the freeze
    rr = request_return(c, token(world, "ben"), loan["id"])
    assert rr.status_code == 201
    r = accept_return(c, token(world, "ann"), rr.json()["id"])
    assert r.status_code == 200
    assert r.json()["on_loan"] is False


# --------------------------------------------------------------------------- #
# Recall: freezes the subtree, never blocks returns
# --------------------------------------------------------------------------- #


def test_recall_stops_new_lending_but_returns_continue(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    l1 = lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)

    pending = offer_loan(c, token(world, "cat"), "a1", h["dan"]["id"], ttl_seconds=900)
    assert pending.status_code == 201
    pending_id = pending.json()["id"]

    # only the root lender (the owner) may recall the root loan
    r = recall(c, token(world, "cat"), l1["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_RECALL_AUTHORIZED"

    r = recall(c, token(world, "ann"), l1["id"])
    assert r.status_code == 200, r.text
    assert r.json()["recalled"] is True

    # double recall is a no-op error; the pending downstream offer is void
    r = recall(c, token(world, "ann"), l1["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "LOAN_ALREADY_RECALLED"
    r = accept_offer(c, token(world, "dan"), pending_id)
    assert r.status_code == 409
    assert r.json()["error"]["offer"]["void_reason"] == "LOAN_RECALLED"

    # the segment-2 lender (ben) can independently recall their own loan too
    r = recall(c, token(world, "ben"), l2["id"])
    assert r.status_code == 200

    # frozen chain: no new lending, but returns still unwind normally
    r = offer_loan(c, token(world, "cat"), "a1", h["eve"]["id"], ttl_seconds=10)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "LOAN_CHAIN_FROZEN"

    rr = request_return(c, token(world, "cat"), l2["id"]).json()
    accept_return(c, token(world, "ben"), rr["id"])
    rr = request_return(c, token(world, "ben"), l1["id"]).json()
    r = accept_return(c, token(world, "ann"), rr["id"])
    assert r.status_code == 200
    assert r.json()["on_loan"] is False


# --------------------------------------------------------------------------- #
# Return-request lifecycle
# --------------------------------------------------------------------------- #


def test_return_requests_are_duplicate_guarded_and_voided_by_handoff(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    l1 = lend("ann", "ben", 3600)

    # only the custodian may request a return
    r = request_return(c, token(world, "cat"), l1["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_CUSTODIAN"

    rr1 = request_return(c, token(world, "ben"), l1["id"])
    assert rr1.status_code == 201
    r = request_return(c, token(world, "ben"), l1["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RETURN_REQUEST_ALREADY_PENDING"

    # before ann receives it, ben re-loans to cat: the pending return dies
    o = offer_loan(c, token(world, "ben"), "a1", h["cat"]["id"], ttl_seconds=1800).json()
    l2 = accept_offer(c, token(world, "cat"), o["id"]).json()
    r = accept_return(c, token(world, "ann"), rr1.json()["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RETURN_REQUEST_CLOSED"
    chain = loan_chain(c, "a1")
    req = next(x for x in chain["return_requests"] if x["id"] == rr1.json()["id"])
    assert req["status"] == "void"
    assert req["void_reason"] == "SUPERSEDED_BY_HANDOFF"

    # only the latest segment's receiver may get the physical item now
    rr2 = request_return(c, token(world, "cat"), l2["id"]).json()
    r = accept_return(c, token(world, "ann"), rr2["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_RETURN_RECEIVER"
    accept_return(c, token(world, "ben"), rr2["id"])
    rr3 = request_return(c, token(world, "ben"), l1["id"]).json()
    r = accept_return(c, token(world, "ann"), rr3["id"])
    assert r.status_code == 200
    assert r.json()["on_loan"] is False


# --------------------------------------------------------------------------- #
# Swap settlements interacting with loans
# --------------------------------------------------------------------------- #


def _settle_cycle_moving_a1_to(world, new_owner_name):
    """Settle ann(a1) -> cat(c1) -> dan(d1): a1's new owner is dan."""
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        ttl_seconds=3600,
    ).json()["id"]
    for name in ("ann", "cat", "dan"):
        assert confirm(c, token(world, name), pid).status_code == 200
    assert c.get(f"/proposals/{pid}").json()["status"] == "settled"
    assert current_holder(c, "a1") == h[new_owner_name]["id"]


def test_swap_while_on_loan_keeps_custody_and_moves_root_rights(world):
    c = world["client"]
    h = world["holders"]

    o = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600).json()
    l1 = accept_offer(c, token(world, "ben"), o["id"]).json()

    # ben asks to return to ann; the return request is still pending
    rr = request_return(c, token(world, "ben"), l1["id"]).json()

    # ownership of a1 moves ann -> dan via a normal swap settlement
    _settle_cycle_moving_a1_to(world, "dan")

    item = c.get("/collectibles/a1").json()
    assert item["owner"]["id"] == h["dan"]["id"]
    assert item["custodian"]["id"] == h["ben"]["id"]  # physical item did not move
    assert item["on_loan"] is True

    chain = loan_chain(c, "a1")
    assert chain["obligation_count"] == 1
    assert chain["obligations"][0]["id"] == l1["id"]  # loan not rewritten/closed
    assert chain["next_handoff"]["to_holder"]["id"] == h["dan"]["id"]
    assert chain["next_handoff"]["return_request_pending"] is False

    # the old return request addressed to ann is dead -- even if ownership
    # later returns to ann, it can never be used
    r = accept_return(c, token(world, "dan"), rr["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RETURN_REQUEST_CLOSED"

    # old owner lost root recall rights; the new owner holds them
    r = recall(c, token(world, "ann"), l1["id"])
    assert r.status_code == 403
    r = recall(c, token(world, "dan"), l1["id"])
    assert r.status_code == 200

    # the return now completes against the new owner
    rr2 = request_return(c, token(world, "ben"), l1["id"]).json()
    assert rr2["to_holder_id"] == h["dan"]["id"]
    r = accept_return(c, token(world, "dan"), rr2["id"])
    assert r.status_code == 200
    chain = r.json()
    assert chain["on_loan"] is False
    assert chain["custodian"]["id"] == h["dan"]["id"]


def test_swap_keeps_valid_downstream_offers_alive(world):
    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)

    # a valid downstream handoff request, still pending
    o = offer_loan(c, token(world, "cat"), "a1", h["eve"]["id"], ttl_seconds=900)
    assert o.status_code == 201
    downstream = o.json()

    _settle_cycle_moving_a1_to(world, "dan")

    # the downstream offer survives the ownership change and still works
    r = accept_offer(c, token(world, "eve"), downstream["id"])
    assert r.status_code == 200, r.text
    chain = loan_chain(c, "a1")
    assert chain["custodian"]["id"] == h["eve"]["id"]
    assert [x["id"] for x in chain["obligations"]][1] == l2["id"]
    assert chain["owner"]["id"] == h["dan"]["id"]
    assert chain["next_handoff"]["to_holder"]["id"] == h["cat"]["id"]


def test_swap_of_idle_item_voids_owner_offers_and_moves_physical_item(world):
    c = world["client"]
    h = world["holders"]

    o = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600)
    assert o.status_code == 201
    offer_id = o.json()["id"]

    _settle_cycle_moving_a1_to(world, "dan")

    r = accept_offer(c, token(world, "ben"), offer_id)
    assert r.status_code == 409
    assert r.json()["error"]["offer"]["void_reason"] == "OWNERSHIP_CHANGED"
    chain = loan_chain(c, "a1")
    assert chain["on_loan"] is False
    assert chain["custodian"]["id"] == h["dan"]["id"]  # new owner physically holds it

    # the new owner may start a fresh root loan
    r = offer_loan(c, token(world, "dan"), "a1", h["eve"]["id"], ttl_seconds=60)
    assert r.status_code == 201, r.text


# --------------------------------------------------------------------------- #
# Persistence across a service restart
# --------------------------------------------------------------------------- #


def test_loan_state_survives_service_restart(world, tmp_path):
    from app.clock import Clock
    from app.main import create_app
    from fastapi.testclient import TestClient

    c = world["client"]
    h = world["holders"]

    def lend(frm, to, ttl):
        o = offer_loan(c, token(world, frm), "a1", h[to]["id"], ttl_seconds=ttl).json()
        return accept_offer(c, token(world, to), o["id"]).json()

    l1 = lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)
    db_path = world["app"].state.db_path

    # restart the service against the same SQLite file with a pinned clock
    app2 = create_app(db_path=db_path, clock=Clock(mode="fixed", now=world["clock"].now()))
    with TestClient(app2) as c2:
        chain = c2.get("/collectibles/a1/loans").json()
        assert chain["on_loan"] is True
        assert chain["custodian"]["id"] == h["cat"]["id"]
        assert chain["owner"]["id"] == h["ann"]["id"]
        assert [o["id"] for o in chain["obligations"]] == [l1["id"], l2["id"]]
        assert chain["next_handoff"]["to_holder"]["id"] == h["ben"]["id"]

        # the chain keeps operating after restart
        rr = c2.post(
            f"/loans/{l2['id']}/return-requests",
            headers={"X-Holder-Token": token(world, "cat")},
        ).json()
        r = c2.post(
            f"/loans/return-requests/{rr['id']}/accept",
            headers={"X-Holder-Token": token(world, "ben")},
        )
        assert r.status_code == 200
        assert r.json()["obligation_count"] == 1
