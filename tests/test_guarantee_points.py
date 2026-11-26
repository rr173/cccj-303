"""Guarantee points (担保积分) on top of touring loans.

Points are internal, group-only scrip -- no payment path exists.  Trustees
grant points with an idempotent reference and a token independent of member
tokens; accepting a loan offer freezes the agreed guarantee out of the
borrower's available balance; the actual return receiver has 48 hours to file
one damage claim; an unclaimed escrow is released by the deterministic sweep
and a claimed one stays frozen until a trustee settles it.

The ``world`` fixture pins the clock at T0 with holders
ann/ben/cat/dan/eve/zed and items a1 (ann), b1 (ben), c1 (cat), d1 (dan),
e1 (eve).
"""

from __future__ import annotations

import sqlite3
import threading

from .conftest import (
    accept_offer,
    accept_return,
    decide_claim,
    file_claim,
    grant_points,
    guarantee_view,
    loan_chain,
    make_trustee,
    my_points,
    offer_loan,
    offer_loan_guaranteed,
    request_return,
    token,
)


# --------------------------------------------------------------------------- #
# Trustee identity and idempotent grants
# --------------------------------------------------------------------------- #


def test_trustee_bootstrap_and_independent_token(world):
    c = world["client"]
    # the first trustee bootstraps without any token
    r = c.post("/trustees", json={"name": "理事甲"})
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["bootstrap"] is True
    assert first["token"]

    # a second trustee needs an existing trustee token
    r = c.post("/trustees", json={"name": "理事乙"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "MISSING_TRUSTEE_TOKEN"

    # a member token is not a trustee token
    r = c.post(
        "/trustees",
        json={"name": "理事乙"},
        headers={"X-Trustee-Token": token(world, "ann")},
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_TRUSTEE_TOKEN"

    r = c.post(
        "/trustees",
        json={"name": "理事乙"},
        headers={"X-Trustee-Token": first["token"]},
    )
    assert r.status_code == 201
    listing = c.get("/trustees").json()
    assert {t["id"] for t in listing} == {first["id"], r.json()["id"]}
    # trustee tokens are never listed
    assert all("token" not in t for t in listing)


def test_grant_requires_trustee_and_positive_integer(world):
    c = world["client"]
    h = world["holders"]
    trustee = make_trustee(c)
    th = trustee["token"]

    # member token cannot grant
    r = grant_points(c, token(world, "ann"), h["ben"]["id"], 10, "R-1")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_TRUSTEE_TOKEN"

    # zero / negative / non-integer amounts are rejected
    for bad in (0, -5):
        r = grant_points(c, th, h["ben"]["id"], bad, f"R-{bad}")
        assert r.status_code == 422
    r = c.post(
        "/points/grants",
        json={"holder_id": h["ben"]["id"], "amount": 1.5, "reference": "R-x"},
        headers={"X-Trustee-Token": th},
    )
    assert r.status_code == 422
    # grants cannot target a merged-away profile
    assert my_points(c, token(world, "ben"))["available_points"] == 0


def test_grant_reference_is_idempotent_and_conflicts_are_rejected(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]

    r = grant_points(c, th, h["ben"]["id"], 100, "G-1")
    assert r.status_code == 201
    assert r.json()["idempotent_replay"] is False

    # exact replay settles once: balance does not move again
    r2 = grant_points(c, th, h["ben"]["id"], 100, "G-1")
    assert r2.status_code == 201
    body = r2.json()
    assert body["idempotent_replay"] is True
    assert body["ledger_id"] == r.json()["ledger_id"]
    assert my_points(c, token(world, "ben"))["available_points"] == 100

    # same reference, different amount -> rejected
    r = grant_points(c, th, h["ben"]["id"], 99, "G-1")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "GRANT_REFERENCE_CONFLICT"
    assert err["existing_amount"] == 100

    # same reference, different payee -> rejected
    r = grant_points(c, th, h["cat"]["id"], 100, "G-1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "GRANT_REFERENCE_CONFLICT"

    # a different reference is a fresh grant
    r = grant_points(c, th, h["ben"]["id"], 25, "G-2")
    assert r.status_code == 201
    assert my_points(c, token(world, "ben"))["available_points"] == 125


# --------------------------------------------------------------------------- #
# Freezing on acceptance: balance gating, zero default, independent segments
# --------------------------------------------------------------------------- #


def _lend_with_guarantee(world, frm, to, amount, item="a1", ttl=3600):
    c = world["client"]
    h = world["holders"]
    r = offer_loan_guaranteed(c, token(world, frm), item, h[to]["id"], amount, ttl)
    assert r.status_code == 201, r.text
    offer = r.json()
    assert offer["guarantee_amount"] == amount
    r = accept_offer(c, token(world, to), offer["id"])
    return offer, r


def test_insufficient_points_blocks_handoff_but_offer_stays_pending(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 50, "G-1")

    offer = offer_loan_guaranteed(
        c, token(world, "ann"), "a1", h["ben"]["id"], 60
    ).json()
    r = accept_offer(c, token(world, "ben"), offer["id"])
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "INSUFFICIENT_POINTS"
    assert err["available_points"] == 50
    assert err["shortfall"] == 10

    # nothing was frozen and no loan exists: no partial state
    pts = my_points(c, token(world, "ben"))
    assert pts["available_points"] == 50
    assert pts["frozen_points"] == 0
    assert loan_chain(c, "a1")["on_loan"] is False
    assert c.get("/loans/offers", params={"item_id": "a1"}).json()[0]["status"] == "pending"

    # after the member tops up, the still-valid offer can be accepted
    grant_points(c, th, h["ben"]["id"], 10, "G-2")
    r = accept_offer(c, token(world, "ben"), offer["id"])
    assert r.status_code == 200, r.text
    loan = r.json()
    assert loan["guarantee_amount"] == 60
    pts = my_points(c, token(world, "ben"))
    assert pts["available_points"] == 0
    assert pts["frozen_points"] == 60
    assert pts["open_guarantees"][0]["loan_id"] == loan["id"]


def test_zero_guarantee_defaults_and_legacy_records_behave_as_zero(world):
    c = world["client"]
    h = world["holders"]
    # an offer without the field at all defaults to zero and needs no points
    r = offer_loan(c, token(world, "ann"), "a1", h["ben"]["id"], ttl_seconds=3600)
    assert r.status_code == 201
    assert r.json()["guarantee_amount"] == 0
    loan = accept_offer(c, token(world, "ben"), r.json()["id"]).json()
    assert loan["guarantee_amount"] == 0
    assert my_points(c, token(world, "ben"))["frozen_points"] == 0
    # no escrow row exists for a zero-guarantee segment
    gv = guarantee_view(c, loan["id"], holder_token=token(world, "ben")).json()
    assert gv["status"] == "none"
    assert gv["claim"] is None


def test_each_segment_freeze_is_independent(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 40, "GB")
    grant_points(c, th, h["cat"]["id"], 30, "GC")

    # root ann -> ben guarantee 40
    _, r1 = _lend_with_guarantee(world, "ann", "ben", 40)
    l1 = r1.json()
    # re-loan ben -> cat guarantee 30 (cat's own points frozen)
    _, r2 = _lend_with_guarantee(world, "ben", "cat", 30)
    l2 = r2.json()

    assert my_points(c, token(world, "ben"))["frozen_points"] == 40
    assert my_points(c, token(world, "cat"))["frozen_points"] == 30

    # returning the downstream segment does not release the upstream freeze
    rr = request_return(c, token(world, "cat"), l2["id"]).json()
    accept_return(c, token(world, "ben"), rr["id"])
    assert my_points(c, token(world, "cat"))["frozen_points"] == 30  # window open
    assert my_points(c, token(world, "ben"))["frozen_points"] == 40

    # recall / overdue of the root also cannot release its own guarantee
    chain = loan_chain(c, "a1")
    assert chain["obligation_count"] == 1
    rr = request_return(c, token(world, "ben"), l1["id"]).json()
    accept_return(c, token(world, "ann"), rr["id"])
    assert my_points(c, token(world, "ben"))["frozen_points"] == 40


# --------------------------------------------------------------------------- #
# The 48-hour claim window and its sweep
# --------------------------------------------------------------------------- #


def _return_segment(world, loan, custodian_name, receiver_name):
    c = world["client"]
    rr = request_return(c, token(world, custodian_name), loan["id"])
    assert rr.status_code == 201, rr.text
    r = accept_return(c, token(world, receiver_name), rr.json()["id"])
    assert r.status_code == 200, r.text
    return r.json()


def test_claim_window_lifecycle_and_auto_release(world):
    c = world["client"]
    h = world["holders"]
    clock = world["clock"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()

    # before return there is no claim window and claims are impossible
    gv = guarantee_view(c, loan["id"], holder_token=token(world, "ann")).json()
    assert gv["window"] is None
    r = file_claim(c, token(world, "ann"), loan["id"], 10)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "LOAN_NOT_RETURNED"

    _return_segment(world, loan, "ben", "ann")
    gv = guarantee_view(c, loan["id"], holder_token=token(world, "ann")).json()
    assert gv["status"] == "frozen"
    assert gv["window"]["seconds_remaining"] == 48 * 3600
    assert gv["window"]["claim_filed"] is False
    # freeze still fully on
    assert my_points(c, token(world, "ben"))["frozen_points"] == 60

    # one second before the deadline a claim is still accepted
    clock.advance(48 * 3600 - 1)
    r = file_claim(c, token(world, "ann"), loan["id"], 40, "瓶口磕伤")
    assert r.status_code == 201, r.text

    # at/after the deadline no *new* claim can be filed on another escrow; for
    # this one a claim already exists, so it stays frozen pending the trustee
    clock.advance(1)
    r = file_claim(c, token(world, "ann"), loan["id"], 5, "再报一次")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CLAIM_ALREADY_FILED"
    # the sweep must not release an escrow that has a claim
    c.post("/tick")
    assert my_points(c, token(world, "ben"))["frozen_points"] == 60

    # unclaimed escrow: a second segment lapses and the sweep releases it
    grant_points(c, th, h["cat"]["id"], 15, "G-2")
    _, r2 = _lend_with_guarantee(world, "ann", "cat", 15)
    loan2 = r2.json()
    _return_segment(world, loan2, "cat", "ann")
    assert my_points(c, token(world, "cat"))["frozen_points"] == 15
    # loan2's window opens at the current (already advanced) clock; cross it
    clock.advance(48 * 3600 + 1)
    # the next ordinary read triggers the deterministic sweep
    pts = my_points(c, token(world, "cat"))
    assert pts["frozen_points"] == 0
    assert pts["available_points"] == 15
    gv = guarantee_view(c, loan2["id"], holder_token=token(world, "cat")).json()
    assert gv["status"] == "released"
    assert gv["settlement"]["reason"] == "NO_CLAIM_WITHIN_48H"
    # a late filing is impossible
    r = file_claim(c, token(world, "ann"), loan2["id"], 5, "迟报")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "GUARANTEE_CLOSED"


def test_downtime_across_deadline_is_reflected_on_next_query(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 20, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 20)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")

    # simulate the service being stopped across the deadline, then restarted
    db_path = world["app"].state.db_path
    from app.clock import Clock
    from app.main import create_app
    from fastapi.testclient import TestClient

    world["clock"].advance(48 * 3600 + 5)
    app2 = create_app(db_path=db_path, clock=Clock(mode="fixed", now=world["clock"].now()))
    with TestClient(app2) as c2:
        pts = c2.get(
            "/points/me", headers={"X-Holder-Token": token(world, "ben")}
        ).json()
        assert pts["frozen_points"] == 0
        assert pts["available_points"] == 20


# --------------------------------------------------------------------------- #
# Claim filing rules
# --------------------------------------------------------------------------- #


def test_only_actual_return_receiver_may_claim_and_amount_is_bounded(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")

    # the borrower and unrelated members cannot file
    r = file_claim(c, token(world, "ben"), loan["id"], 10)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_CLAIM_AUTHORIZED"
    r = file_claim(c, token(world, "cat"), loan["id"], 10)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_CLAIM_AUTHORIZED"

    # claim must be a positive integer not exceeding the guarantee
    r = file_claim(c, token(world, "ann"), loan["id"], 61, "超额")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "CLAIM_EXCEEDS_GUARANTEE"
    r = c.post(
        f"/loans/{loan['id']}/claims",
        json={"amount": 0, "description": "零额"},
        headers={"X-Holder-Token": token(world, "ann")},
    )
    assert r.status_code == 422
    r = c.post(
        f"/loans/{loan['id']}/claims",
        json={"amount": 30, "description": ""},
        headers={"X-Holder-Token": token(world, "ann")},
    )
    assert r.status_code == 422

    r = file_claim(c, token(world, "ann"), loan["id"], 40, "瓶口裂纹")
    assert r.status_code == 201
    claim = r.json()
    assert claim["amount"] == 40
    assert claim["status"] == "open"

    # exactly one claim per segment
    r = file_claim(c, token(world, "ann"), loan["id"], 10, "第二次")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CLAIM_ALREADY_FILED"

    # it appears in the member's own claim list and the trustee work queue
    mine = c.get("/claims/me", headers={"X-Holder-Token": token(world, "ann")}).json()
    assert [x["id"] for x in mine] == [claim["id"]]
    queue = c.get("/claims", headers={"X-Trustee-Token": th}).json()
    assert any(x["id"] == claim["id"] and x["status"] == "open" for x in queue)
    # members cannot read the trustee queue
    assert c.get("/claims", headers={"X-Holder-Token": token(world, "ben")}).status_code == 401


def test_ownership_change_after_return_keeps_claim_with_original_receiver(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")

    # a later swap moves ownership of a1 from ann to dan; the claim right does
    # not move -- it stays with the person who actually received the return.
    from .conftest import confirm, create_proposal, cycle

    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        ttl_seconds=3600,
    ).json()["id"]
    for name in ("ann", "cat", "dan"):
        assert confirm(c, token(world, name), pid).status_code == 200

    # dan is now owner but never received this return: no claim right
    r = file_claim(c, token(world, "dan"), loan["id"], 10, "新主人报案")
    assert r.status_code == 403
    # ann still can
    r = file_claim(c, token(world, "ann"), loan["id"], 20, "原接收人报案")
    assert r.status_code == 201
    gv = guarantee_view(c, loan["id"], trustee_token=th).json()
    assert gv["return_receiver_actual"]["id"] == h["ann"]["id"]


# --------------------------------------------------------------------------- #
# Trustee decisions
# --------------------------------------------------------------------------- #


def test_trustee_approval_pays_receiver_and_refunds_the_rest(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    claim = file_claim(c, token(world, "ann"), loan["id"], 40, "裂纹").json()

    # approval above the claimed amount is rejected
    r = decide_claim(c, th, claim["id"], "approved", approved_amount=41)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "APPROVAL_EXCEEDS_CLAIM"

    # approve 30 (<= claimed 40): receiver +30, borrower gets 30 back
    r = decide_claim(c, th, claim["id"], "approved", approved_amount=30, note="部分")
    assert r.status_code == 200
    gv = r.json()
    assert gv["status"] == "resolved"
    assert gv["settlement"]["approved_amount"] == 30
    assert gv["settlement"]["refunded_amount"] == 30

    ann = c.get(f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}).json()
    ben = my_points(c, token(world, "ben"))
    assert ann["available_points"] == 30
    assert ben["available_points"] == 30
    assert ben["frozen_points"] == 0

    # the claim is terminal: a duplicate decision cannot pay twice
    r = decide_claim(c, th, claim["id"], "approved", approved_amount=30)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CLAIM_ALREADY_DECIDED"
    # balances unchanged
    assert my_points(c, token(world, "ben"))["available_points"] == 30
    assert c.get(
        f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}
    ).json()["available_points"] == 30


def test_trustee_rejection_refunds_the_full_guarantee(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    claim = file_claim(c, token(world, "ann"), loan["id"], 40, "裂纹").json()

    r = decide_claim(c, th, claim["id"], "rejected", note="不属于借展损坏")
    assert r.status_code == 200
    gv = r.json()
    assert gv["status"] == "resolved"
    assert gv["settlement"]["approved_amount"] == 0
    assert gv["settlement"]["refunded_amount"] == 60
    ben = my_points(c, token(world, "ben"))
    assert ben["available_points"] == 60
    assert ben["frozen_points"] == 0
    # receiver gets nothing
    assert c.get(
        f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}
    ).json()["available_points"] == 0


# --------------------------------------------------------------------------- #
# Same-account settlement after a merge
# --------------------------------------------------------------------------- #


def test_same_account_settlement_refunds_immediately_without_claim_window(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    # alice (a second profile) owns al1 and lends to ben with a guarantee
    alice = c.post("/holders", json={"name": "alice"}).json()
    world["holders"]["alice"] = alice
    c.post(
        "/collectibles",
        json={"id": "al1", "name": "第二账户藏品"},
        headers={"X-Holder-Token": alice["token"]},
    )
    grant_points(c, th, h["ben"]["id"], 30, "G-1")
    offer = offer_loan_guaranteed(
        c, alice["token"], "al1", h["ben"]["id"], 30
    ).json()
    loan = accept_offer(c, token(world, "ben"), offer["id"]).json()
    assert my_points(c, token(world, "ben"))["frozen_points"] == 30

    # merge alice into ben: both sides of the root segment become one account
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["ben"]["id"],
            "keep_token": h["ben"]["token"],
            "merge_holder_id": alice["id"],
            "merge_token": alice["token"],
        },
    )
    assert r.status_code == 200
    rr = request_return(c, token(world, "ben"), loan["id"]).json()
    done = accept_return(c, token(world, "ben"), rr["id"])
    assert done.status_code == 200
    assert done.json()["return_requests"][0]["completion_kind"] == (
        "SAME_ACCOUNT_AFTER_MERGE"
    )

    # full refund on the spot, no claim window exists
    pts = my_points(c, token(world, "ben"))
    assert pts["available_points"] == 30
    assert pts["frozen_points"] == 0
    gv = guarantee_view(c, loan["id"], holder_token=token(world, "ben")).json()
    assert gv["status"] == "released"
    assert gv["window"] is None
    assert gv["settlement"]["reason"] == "SAME_ACCOUNT_AFTER_MERGE"
    r = file_claim(c, token(world, "ben"), loan["id"], 5, "无窗口")
    assert r.status_code == 409
    assert r.json()["error"]["code"] in {"NO_CLAIM_WINDOW", "GUARANTEE_CLOSED"}


# --------------------------------------------------------------------------- #
# Merging profiles: balances, open guarantees and claim rights
# --------------------------------------------------------------------------- #


def test_merge_folds_balances_guarantees_and_claim_rights(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    # ben has two profiles; each holds points and one is an open borrower
    ben2 = c.post("/holders", json={"name": "ben2"}).json()
    world["holders"]["ben2"] = ben2
    grant_points(c, th, h["ben"]["id"], 40, "G-1")
    grant_points(c, th, ben2["id"], 25, "G-2")

    _, r = _lend_with_guarantee(world, "ann", "ben", 30)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    # ann (the receiver) also has a duplicate profile to test claim-right merge
    ann2 = c.post("/holders", json={"name": "ann2"}).json()
    world["holders"]["ann2"] = ann2
    claim = file_claim(c, token(world, "ann"), loan["id"], 20, "裂纹").json()

    available_before = my_points(c, token(world, "ben"))
    assert available_before["available_points"] == 10  # 40 - 30 frozen
    assert available_before["frozen_points"] == 30

    # merge ben2 into ben: available points fold in, the freeze survives
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["ben"]["id"],
            "keep_token": h["ben"]["token"],
            "merge_holder_id": ben2["id"],
            "merge_token": ben2["token"],
        },
    )
    assert r.status_code == 200
    pts = my_points(c, token(world, "ben"))
    assert pts["available_points"] == 35  # 10 + 25
    assert pts["frozen_points"] == 30
    assert pts["open_guarantees"][0]["loan_id"] == loan["id"]

    # merge ann2 into ann: the claim right resolves to the surviving account
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["ann"]["id"],
            "keep_token": h["ann"]["token"],
            "merge_holder_id": ann2["id"],
            "merge_token": ann2["token"],
        },
    )
    assert r.status_code == 200
    # the open claim is still there and still decidable; historical claimant id
    # is preserved while the account resolves to ann
    queue = c.get("/claims", headers={"X-Trustee-Token": th}).json()
    row = next(x for x in queue if x["id"] == claim["id"])
    assert row["status"] == "open"
    assert row["claimant_account_id"] == h["ann"]["id"]
    gv = guarantee_view(c, loan["id"], trustee_token=th).json()
    assert gv["borrower"]["id"] == h["ben"]["id"]  # snapshot party id kept
    assert gv["borrower"]["account_id"] == h["ben"]["id"]

    # deciding after the merges still moves money exactly once
    r = decide_claim(c, th, claim["id"], "approved", approved_amount=20)
    assert r.status_code == 200
    assert my_points(c, token(world, "ben"))["frozen_points"] == 0
    # ben gets the 10 remainder back on top of the 35 available
    assert my_points(c, token(world, "ben"))["available_points"] == 45
    assert c.get(
        f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}
    ).json()["available_points"] == 20


def test_claim_survives_merge_moving_both_sides_to_one_account(world):
    """An existing claim is not invalidated by a merge; if the final payment
    lands on one account, payout and refund are each booked exactly once."""
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    c.post(
        "/collectibles",
        json={"id": "x1", "name": "eve 的藏品"},
        headers={"X-Holder-Token": token(world, "eve")},
    )
    # eve lends x1 to dan; only the borrower (dan) needs the frozen points
    grant_points(c, th, h["dan"]["id"], 50, "G-2")
    offer = offer_loan_guaranteed(
        c, token(world, "eve"), "x1", h["dan"]["id"], 50
    ).json()
    loan = accept_offer(c, token(world, "dan"), offer["id"]).json()
    _return_segment(world, loan, "dan", "eve")
    claim = file_claim(c, token(world, "eve"), loan["id"], 50, "撕破").json()

    # merge the receiver (eve) and the borrower (dan) into one account
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["eve"]["id"],
            "keep_token": h["eve"]["token"],
            "merge_holder_id": h["dan"]["id"],
            "merge_token": h["dan"]["token"],
        },
    )
    assert r.status_code == 200
    # the claim remains open and trustee-decidable
    assert c.get("/claims", headers={"X-Trustee-Token": th}).json()[0]["id"] == claim["id"]
    r = decide_claim(c, th, claim["id"], "approved", approved_amount=50)
    assert r.status_code == 200
    # exactly one payout (50) and no refund row: the single surviving account
    # ends with 50 available, not 100
    pts = my_points(c, token(world, "eve"))
    assert pts["available_points"] == 50
    assert pts["frozen_points"] == 0

    db_path = world["app"].state.db_path
    conn = sqlite3.connect(db_path)
    try:
        kinds = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT kind, COUNT(*) FROM point_ledger "
                "WHERE ref_kind = 'escrow' GROUP BY kind"
            )
        }
        assert kinds.get("freeze") == 1
        assert kinds.get("payout") == 1
        assert kinds.get("refund", 0) == 0  # remainder was zero
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Visibility
# --------------------------------------------------------------------------- #


def test_guarantee_visibility_is_restricted_to_parties_and_trustees(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()

    # no credentials at all
    assert guarantee_view(c, loan["id"]).status_code == 401
    # unrelated member
    r = guarantee_view(c, loan["id"], holder_token=token(world, "cat"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_GUARANTEE_PARTY"
    # borrower and prospective receiver may read it before the return
    assert guarantee_view(c, loan["id"], holder_token=token(world, "ben")).status_code == 200
    assert guarantee_view(c, loan["id"], holder_token=token(world, "ann")).status_code == 200
    # trustee may read any segment
    gv = guarantee_view(c, loan["id"], trustee_token=th).json()
    assert gv["guarantee_amount"] == 60
    assert gv["borrower"]["id"] == h["ben"]["id"]
    assert gv["return_receiver"]["id"] == h["ann"]["id"]

    # the ordinary loan view carries the amount but never the private escrow
    plain = c.get(f"/loans/{loan['id']}").json()
    assert plain["guarantee_amount"] == 60
    assert "window" not in plain


# --------------------------------------------------------------------------- #
# Races: one freeze, one payout, one refund no matter the contention
# --------------------------------------------------------------------------- #


def _race(callables):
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


def test_concurrent_acceptances_freeze_once_or_not_at_all(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    # two sibling offers in the same custody period; only one can win
    o1 = offer_loan_guaranteed(c, token(world, "ann"), "a1", h["ben"]["id"], 60).json()
    o2 = offer_loan_guaranteed(c, token(world, "ann"), "a1", h["cat"]["id"], 60).json()
    grant_points(c, th, h["cat"]["id"], 60, "G-2")

    results = _race([
        lambda: accept_offer(c, token(world, "ben"), o1["id"]),
        lambda: accept_offer(c, token(world, "cat"), o2["id"]),
    ])
    assert sorted(r.status_code for r in results) == [200, 409]
    # exactly one freeze exists system-wide
    db_path = world["app"].state.db_path
    conn = sqlite3.connect(db_path)
    try:
        freezes = conn.execute(
            "SELECT COUNT(*) FROM point_ledger WHERE kind = 'freeze'"
        ).fetchone()[0]
        escrows = conn.execute(
            "SELECT COUNT(*) FROM point_escrows"
        ).fetchone()[0]
        assert freezes == 1
        assert escrows == 1
    finally:
        conn.close()


def test_concurrent_claim_decisions_settle_once(world):
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    claim = file_claim(c, token(world, "ann"), loan["id"], 40, "裂纹").json()

    results = _race([
        lambda: decide_claim(c, th, claim["id"], "approved", approved_amount=40),
        lambda: decide_claim(c, th, claim["id"], "approved", approved_amount=40),
        lambda: decide_claim(c, th, claim["id"], "rejected"),
    ])
    assert sorted(r.status_code for r in results) == [200, 409, 409]
    winner = next(r for r in results if r.status_code == 200).json()
    decision = winner["claim"]["status"]
    # money moved exactly once each, according to whichever decision won
    db_path = world["app"].state.db_path
    conn = sqlite3.connect(db_path)
    try:
        counts = dict(
            conn.execute(
                "SELECT kind, COUNT(*) FROM point_ledger "
                "WHERE ref_kind = 'escrow' GROUP BY kind"
            ).fetchall()
        )
        if decision == "approved":
            assert counts.get("payout") == 1
            assert counts.get("refund") == 1
            expected_ben, expected_ann = 20, 40
        else:
            assert "payout" not in counts
            assert counts.get("refund") == 1
            expected_ben, expected_ann = 60, 0
    finally:
        conn.close()
    ben = my_points(c, token(world, "ben"))
    ann = c.get(
        f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}
    ).json()
    assert ben["available_points"] == expected_ben
    assert ann["available_points"] == expected_ann
    assert ben["frozen_points"] == 0


def test_concurrent_sweep_and_filing_never_double_release(world):
    c = world["client"]
    h = world["holders"]
    clock = world["clock"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 20, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 20)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    clock.advance(48 * 3600)  # reach the deadline

    # race an on-time-ish claim (the clock is exactly at the deadline, so the
    # window is closed) against the sweep; either way the escrow settles once
    results = _race([
        lambda: file_claim(c, token(world, "ann"), loan["id"], 20, "临界"),
        lambda: c.post("/tick"),
    ])
    claim_result = next(
        r for r in results if hasattr(r, "request") and "claims" in r.request.url.path
    )
    assert claim_result.status_code == 409  # at the deadline filing is forbidden
    pts = my_points(c, token(world, "ben"))
    assert pts["frozen_points"] == 0
    assert pts["available_points"] == 20
    db_path = world["app"].state.db_path
    conn = sqlite3.connect(db_path)
    try:
        releases = conn.execute(
            "SELECT COUNT(*) FROM point_ledger WHERE kind = 'release'"
        ).fetchone()[0]
        assert releases == 1
    finally:
        conn.close()


def test_guarantee_state_survives_service_restart(world):
    """Escrows, claim windows and open claims all recover from SQLite."""
    from app.clock import Clock
    from app.main import create_app
    from fastapi.testclient import TestClient

    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 60, "G-1")
    _, r = _lend_with_guarantee(world, "ann", "ben", 60)
    loan = r.json()
    _return_segment(world, loan, "ben", "ann")
    claim = file_claim(c, token(world, "ann"), loan["id"], 40, "裂纹").json()

    db_path = world["app"].state.db_path
    app2 = create_app(db_path=db_path, clock=Clock(mode="fixed", now=world["clock"].now()))
    with TestClient(app2) as c2:
        # the freeze and the open claim are still there
        pts = c2.get(
            "/points/me", headers={"X-Holder-Token": token(world, "ben")}
        ).json()
        assert pts["frozen_points"] == 60
        gv = c2.get(
            f"/loans/{loan['id']}/guarantee",
            headers={"X-Holder-Token": token(world, "ann")},
        ).json()
        assert gv["status"] == "frozen"
        assert gv["window"]["claim_filed"] is True
        assert gv["claim"]["id"] == claim["id"]
        # the trustee can still settle it after the restart
        dec = c2.post(
            f"/claims/{claim['id']}/decision",
            json={"decision": "approved", "approved_amount": 25},
            headers={"X-Trustee-Token": th},
        )
        assert dec.status_code == 200
        assert dec.json()["settlement"]["refunded_amount"] == 35
        pts = c2.get(
            "/points/me", headers={"X-Holder-Token": token(world, "ben")}
        ).json()
        assert pts["frozen_points"] == 0
        assert pts["available_points"] == 35


def test_ledger_and_escrow_invariants_hold_in_sqlite(world):
    """Hard database-level guarantees across a mixed lifecycle scenario."""
    c = world["client"]
    h = world["holders"]
    th = make_trustee(c)["token"]
    grant_points(c, th, h["ben"]["id"], 100, "G-1")
    _, r1 = _lend_with_guarantee(world, "ann", "ben", 40)
    l1 = r1.json()
    _, r2 = _lend_with_guarantee(world, "ben", "cat", 0)  # zero-guarantee segment
    l2 = r2.json()
    _return_segment(world, l2, "cat", "ben")
    _return_segment(world, l1, "ben", "ann")
    claim = file_claim(c, token(world, "ann"), l1["id"], 30, "裂纹").json()
    decide_claim(c, th, claim["id"], "approved", approved_amount=25)

    db_path = world["app"].state.db_path
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        # every ledger amount is a positive integer
        bad = conn.execute(
            "SELECT COUNT(*) FROM point_ledger WHERE amount <= 0"
        ).fetchone()[0]
        assert bad == 0
        # one freeze / one payout+refund per escrow, enforced both by data and
        # by the partial unique indexes
        escrow_ids = [
            row[0] for row in conn.execute("SELECT id FROM point_escrows")
        ]
        assert len(escrow_ids) == 1  # the zero-guarantee segment has no escrow
        for eid in escrow_ids:
            for kind in ("freeze", "release", "payout", "refund"):
                n = conn.execute(
                    "SELECT COUNT(*) FROM point_ledger "
                    "WHERE ref_kind = 'escrow' AND ref_id = ? AND kind = ?",
                    (eid, kind),
                ).fetchone()[0]
                assert n <= 1
        # the zero-guarantee loan carries zero and no escrow
        assert conn.execute(
            "SELECT guarantee_amount FROM loans WHERE id = ?", (l2["id"],)
        ).fetchone()[0] == 0
        # conservation: grants == available + frozen + payouts to others
        grants = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM point_ledger WHERE kind = 'grant'"
        ).fetchone()[0]
        payouts = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM point_ledger WHERE kind = 'payout'"
        ).fetchone()[0]
        # ben: 100 granted, 40 frozen then 25 paid out / 15 refunded -> 75
        ben_pts = my_points(c, token(world, "ben"))
        ann_pts = c.get(
            f"/holders/{h['ann']['id']}/points", headers={"X-Trustee-Token": th}
        ).json()
        assert ben_pts["available_points"] == 75
        assert ann_pts["available_points"] == payouts == 25
        assert grants == 100
    finally:
        conn.close()
