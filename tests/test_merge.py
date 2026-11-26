"""Duplicate-profile merging (合档).

A member registered two accounts.  Merging proves control of both tokens and
names the profile to keep.  After the merge only the kept account acts; the
other token is dead, every current right (ownership, custody, recall, return)
follows the kept account, and the old id still resolves to it.  Historical
participant ids are never rewritten.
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
    make_holder,
    make_item,
    offer_loan,
    recall,
    request_return,
    token,
)
from app.clock import Clock
from app.main import create_app
from fastapi.testclient import TestClient


def merge(client, keep_name, merge_name, h):
    return client.post(
        "/holders/merge",
        json={
            "keep_holder_id": h[keep_name]["id"],
            "keep_token": h[keep_name]["token"],
            "merge_holder_id": h[merge_name]["id"],
            "merge_token": h[merge_name]["token"],
        },
    )


def two_accounts(world, name_a="ann", name_b="alice"):
    """Create a second account for the same person (``alice`` by default)."""
    c = world["client"]
    second = make_holder(c, name_b)
    world["holders"][name_b] = second
    return second


# --------------------------------------------------------------------------- #
# Proof of control and the disabled token
# --------------------------------------------------------------------------- #


def test_merge_requires_both_tokens_and_names_the_kept_account(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)

    # wrong keep token: cannot prove control of the account to keep
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["ann"]["id"],
            "keep_token": second["token"],
            "merge_holder_id": second["id"],
            "merge_token": second["token"],
        },
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "MERGE_TOKEN_MISMATCH"

    r = merge(c, "ann", "alice", h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kept"]["id"] == h["ann"]["id"]
    assert body["merged"]["id"] == second["id"]
    assert body["current_account_id"] == h["ann"]["id"]

    # the merged-away token is dead for every write
    r = c.post(
        "/collectibles",
        json={"id": "x1", "name": "新的藏品"},
        headers={"X-Holder-Token": second["token"]},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "HOLDER_MERGED"
    assert r.json()["error"]["current_account_id"] == h["ann"]["id"]

    # the kept token keeps working
    r = c.post(
        "/collectibles",
        json={"id": "x2", "name": "保留账户藏品"},
        headers={"X-Holder-Token": h["ann"]["token"]},
    )
    assert r.status_code == 201, r.text

    # the old id resolves to the account that is effective today
    old = c.get(f"/holders/{second['id']}").json()
    assert old["status"] == "merged"
    assert old["current_account_id"] == h["ann"]["id"]
    assert old["merged_into"] == h["ann"]["id"]


def test_merge_cannot_use_a_merged_account_again(world):
    c = world["client"]
    h = world["holders"]
    other = two_accounts(world, "alice")

    assert merge(c, "ann", "alice", h).status_code == 200

    # a merged account can never be the kept side
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": other["id"],
            "keep_token": other["token"],
            "merge_holder_id": h["ben"]["id"],
            "merge_token": h["ben"]["token"],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLDER_ALREADY_MERGED"
    assert r.json()["error"]["current_account_id"] == h["ann"]["id"]

    # and it cannot be merged away a second time
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["cat"]["id"],
            "keep_token": h["cat"]["token"],
            "merge_holder_id": other["id"],
            "merge_token": other["token"],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] in {
        "INVALID_TOKEN", "HOLDER_MERGED", "HOLDER_ALREADY_MERGED"
    }


def test_merge_rejects_self_merge(world):
    c = world["client"]
    h = world["holders"]
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["ann"]["id"],
            "keep_token": h["ann"]["token"],
            "merge_holder_id": h["ann"]["id"],
            "merge_token": h["ann"]["token"],
        },
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "MERGE_SAME_HOLDER"


# --------------------------------------------------------------------------- #
# Ownership, custody and outstanding loan responsibility move to the keep
# --------------------------------------------------------------------------- #


def test_merge_moves_items_and_keeps_loan_segments_and_deadlines(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    # a second item owned by the duplicate profile
    make_item(c, second["token"], "al1", "第二账户藏品")

    # over time the duplicate profile lent its item along a two-segment chain
    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600)
    assert o.status_code == 201, o.text
    l1 = accept_offer(c, token(world, "ben"), o.json()["id"]).json()
    o = offer_loan(c, token(world, "ben"), "al1", h["cat"]["id"], ttl_seconds=1800)
    assert o.status_code == 201, o.text
    l2 = accept_offer(c, token(world, "cat"), o.json()["id"]).json()

    before = loan_chain(c, "al1")
    assert before["owner"]["id"] == second["id"]

    r = merge(c, "ann", "alice", h)
    assert r.status_code == 200, r.text

    after = loan_chain(c, "al1")
    # items now belong to the kept account
    assert current_holder(c, "al1") == h["ann"]["id"]
    assert after["owner"]["id"] == h["ann"]["id"]
    # no physical movement, same custody and exact same segments/deadlines
    assert after["custodian"]["id"] == h["cat"]["id"]
    assert [o["id"] for o in after["obligations"]] == [l1["id"], l2["id"]]
    assert [o["due_at"] for o in after["obligations"]] == [
        o["due_at"] for o in before["obligations"]
    ]
    assert after["obligation_count"] == 2
    # historical borrower/lender ids are not rewritten; account ids resolve
    assert after["obligations"][0]["lender"]["id"] == second["id"]
    assert after["obligations"][0]["lender_account_id"] == h["ann"]["id"]


def test_merged_token_cannot_act_as_custodian_but_keep_can(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    # the duplicate profile lends its item to ben
    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    loan = accept_offer(c, token(world, "ben"), o["id"]).json()

    assert merge(c, "ann", "alice", h).status_code == 200

    # the merged token cannot recall (root rights follow ownership)
    r = recall(c, second["token"], loan["id"])
    assert r.status_code == 403
    # the kept account can
    r = recall(c, token(world, "ann"), loan["id"])
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------- #
# Same account on both sides of one segment: close, never cross segments
# --------------------------------------------------------------------------- #


def test_merge_makes_segment_both_sides_one_account_close_once(world):
    """The duplicate profile borrowed from ben; merging ben's account into it
    would make both sides one account.  Here we merge the *borrower* profile
    into the lender's account and settle exactly that segment, not the parent."""
    c = world["client"]
    h = world["holders"]

    # second account "alice" owns al1 and lends to ben.
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")
    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    l1 = accept_offer(c, token(world, "ben"), o["id"]).json()
    # ben re-lends to alice (owner as borrower is allowed)
    o = offer_loan(c, token(world, "ben"), "al1", second["id"], ttl_seconds=1800)
    assert o.status_code == 201, o.text
    l2 = accept_offer(c, second["token"], o.json()["id"]).json()

    # Now merge ben's account *and* alice's?  We want the current (latest)
    # segment's borrower (alice) and its return receiver (ben) in one account.
    r = merge(c, "ben", "alice", h)  # keep ben, merge alice into ben
    assert r.status_code == 200, r.text

    chain = loan_chain(c, "al1")
    assert chain["custodian"]["id"] == h["ben"]["id"]
    assert chain["obligation_count"] == 2  # merge must not erase responsibility
    latest = chain["obligations"][-1]
    assert latest["id"] == l2["id"]
    assert latest["same_account_after_merge"] is True
    assert latest["return_receiver"]["id"] == h["ben"]["id"]
    assert chain["next_handoff"]["from_holder"]["id"] == h["ben"]["id"]
    assert chain["next_handoff"]["to_holder"]["id"] == h["ben"]["id"]
    assert chain["next_handoff"]["same_account_after_merge"] is True

    # the merged account closes exactly this segment when its turn comes
    rr = request_return(c, h["ben"]["token"], l2["id"])
    assert rr.status_code == 201, rr.text
    done = accept_return(c, h["ben"]["token"], rr.json()["id"])
    assert done.status_code == 200, done.text
    chain = done.json()
    assert chain["obligation_count"] == 1  # only l2 closed, not l1
    closed = next(x for x in chain["return_requests"] if x["id"] == rr.json()["id"])
    assert closed["completion_kind"] == "SAME_ACCOUNT_AFTER_MERGE"
    assert next(x for x in chain["loans"] if x["id"] == l2["id"])["return_kind"] == (
        "SAME_ACCOUNT_AFTER_MERGE"
    )
    # no physical handoff: the item stays with ben as custodian of l1's segment
    assert chain["custodian"]["id"] == h["ben"]["id"]
    assert chain["obligations"][0]["id"] == l1["id"]


# --------------------------------------------------------------------------- #
# Chain-wide rule: never lend to an account that already owes in the chain
# --------------------------------------------------------------------------- #


def test_merge_cannot_lend_to_account_already_burdened_in_chain(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    # al1: second -> ben (accepted).  second has an obligation in this chain.
    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    accept_offer(c, token(world, "ben"), o["id"])

    # a2 already belongs to ann.  Merge ann + second: the surviving account ann
    # has only been the *owner/lender* of al1 so far, so it may still lend a2.
    assert merge(c, "ann", "alice", h).status_code == 200
    assert c.get("/collectibles/a2").json()["holder"]["id"] == h["ann"]["id"]
    r = offer_loan(c, token(world, "ann"), "a2", h["cat"]["id"], ttl_seconds=60)
    assert r.status_code == 201, r.text
    accept_offer(c, token(world, "cat"), r.json()["id"])
    # Let eve borrow al1, then merge dan into eve (eve keeps).  Eve now has an
    # unreturned obligation in al1's chain and must not be lent to again.
    o = offer_loan(c, token(world, "ben"), "al1", h["eve"]["id"], ttl_seconds=1800)
    assert o.status_code == 201, o.text
    accept_offer(c, token(world, "eve"), o.json()["id"])
    assert merge(c, "eve", "dan", h).status_code == 200
    # the current custodian is eve, so a re-loan to eve is self-lending; use a
    # separate chain owned/lent such that eve is an earlier borrower.  Build
    # one: alice's al1 root lender is ann now; lend to cat then back to eve.
    o = offer_loan(c, token(world, "eve"), "al1", h["cat"]["id"], ttl_seconds=1200)
    assert o.status_code == 201, o.text
    accept_offer(c, token(world, "cat"), o.json()["id"])
    # cat is custodian; it cannot re-lend to eve, who already borrowed above.
    r = offer_loan(c, token(world, "cat"), "al1", h["eve"]["id"], ttl_seconds=600)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BORROWER_ALREADY_IN_CHAIN"


# --------------------------------------------------------------------------- #
# Open proposals and pending handoffs
# --------------------------------------------------------------------------- #


def test_merge_invalidates_open_proposals_and_releases_items(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    # P contains the duplicate profile and locks cat's c1.
    pid = create_proposal(
        c,
        second["token"],
        cycle((second["id"], "al1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        ttl_seconds=3600,
    ).json()["id"]
    assert confirm(c, token(world, "cat"), pid).status_code == 200
    assert c.get("/collectibles/c1").json()["can_be_confirmed_for_other_proposal"] is False

    assert merge(c, "ann", "alice", h).status_code == 200

    view = c.get(f"/proposals/{pid}").json()
    assert view["status"] == "invalidated"
    assert view["outcome"]["code"] == "HOLDER_MERGED"
    assert all(x["active"] is False for x in view["confirmations"])
    # the other participant's item is immediately reusable
    assert c.get("/collectibles/c1").json()["can_be_confirmed_for_other_proposal"] is True


def test_merge_voids_offers_from_and_to_the_profile_but_keeps_unrelated(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    # offer issued by the duplicate profile
    out_offer = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=60)
    assert out_offer.status_code == 201
    # offer addressed to the duplicate profile (ann owns a1 and lends to it)
    in_offer = offer_loan(c, token(world, "ann"), "a1", second["id"], ttl_seconds=60)
    assert in_offer.status_code == 201
    # unrelated offer that must survive the merge
    keep_offer = offer_loan(c, token(world, "cat"), "c1", h["eve"]["id"], ttl_seconds=6000)
    assert keep_offer.status_code == 201

    assert merge(c, "ann", "alice", h).status_code == 200

    offers = {o["id"]: o for o in c.get("/loans/offers").json()}
    assert offers[out_offer.json()["id"]]["status"] == "void"
    assert offers[out_offer.json()["id"]]["void_reason"] == "HOLDER_MERGED"
    assert offers[in_offer.json()["id"]]["status"] == "void"
    assert offers[keep_offer.json()["id"]]["status"] == "pending"
    # the unrelated request still works on its own timeline
    r = accept_offer(c, token(world, "eve"), keep_offer.json()["id"])
    assert r.status_code == 200, r.text


def test_merge_voids_pending_return_request_to_or_from_profile(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    loan = accept_offer(c, token(world, "ben"), o["id"]).json()
    rr = request_return(c, token(world, "ben"), loan["id"])
    assert rr.status_code == 201
    assert rr.json()["to_holder_id"] == second["id"]

    assert merge(c, "ann", "alice", h).status_code == 200

    chain = loan_chain(c, "al1")
    req = next(x for x in chain["return_requests"] if x["id"] == rr.json()["id"])
    assert req["status"] == "void"
    assert req["void_reason"] == "HOLDER_MERGED"


def test_merge_makes_root_borrower_the_current_owner(world):
    """A duplicate profile borrowed the kept account's item; merging them makes
    the root segment's receiver (owner) and borrower one account, so the kept
    account closes it as a same-account settlement."""
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)  # same person as ann

    # ann owns a1 and lends to the duplicate profile
    o = offer_loan(c, token(world, "ann"), "a1", second["id"], ttl_seconds=3600)
    assert o.status_code == 201, o.text
    loan = accept_offer(c, second["token"], o.json()["id"]).json()
    assert loan["same_account_after_merge"] is False

    assert merge(c, "ann", "alice", h).status_code == 200

    chain = loan_chain(c, "a1")
    assert chain["owner"]["id"] == h["ann"]["id"]
    assert chain["custodian"]["id"] == h["ann"]["id"]
    assert chain["obligations"][0]["id"] == loan["id"]
    assert chain["obligations"][0]["same_account_after_merge"] is True
    assert chain["next_handoff"]["same_account_after_merge"] is True

    rr = request_return(c, token(world, "ann"), loan["id"])
    assert rr.status_code == 201, rr.text
    done = accept_return(c, token(world, "ann"), rr.json()["id"])
    assert done.status_code == 200, done.text
    assert done.json()["on_loan"] is False
    seg = next(x for x in done.json()["loans"] if x["id"] == loan["id"])
    assert seg["return_kind"] == "SAME_ACCOUNT_AFTER_MERGE"


def test_voided_return_request_can_be_reissued_by_kept_account(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    loan = accept_offer(c, token(world, "ben"), o["id"]).json()
    rr = request_return(c, token(world, "ben"), loan["id"]).json()
    assert rr["to_holder_id"] == second["id"]

    assert merge(c, "ann", "alice", h).status_code == 200

    # the pending request to the disabled profile was voided ...
    chain = loan_chain(c, "al1")
    old = next(x for x in chain["return_requests"] if x["id"] == rr["id"])
    assert old["status"] == "void"
    # ... but the kept account is now the valid receiver and can re-issue it,
    # and ownership/custody did not change in the meantime
    rr2 = request_return(c, token(world, "ben"), loan["id"])
    assert rr2.status_code == 201, rr2.text
    assert rr2.json()["to_holder_id"] == h["ann"]["id"]
    done = accept_return(c, token(world, "ann"), rr2.json()["id"])
    assert done.status_code == 200
    assert done.json()["on_loan"] is False


# --------------------------------------------------------------------------- #
# Chained merges: an old id finds the final active account
# --------------------------------------------------------------------------- #


def test_chained_merges_resolve_to_final_active_account(world):
    c = world["client"]
    h = world["holders"]
    alice = make_holder(c, "alice")
    bob = make_holder(c, "bob2")
    world["holders"]["alice"] = alice
    world["holders"]["bob2"] = bob
    make_item(c, alice["token"], "al1", "alice 藏品")

    # alice -> ann, then ann -> cat; the kept account can itself be merged away
    assert merge(c, "ann", "alice", h).status_code == 200
    r = c.post(
        "/holders/merge",
        json={
            "keep_holder_id": h["cat"]["id"],
            "keep_token": h["cat"]["token"],
            "merge_holder_id": h["ann"]["id"],
            "merge_token": h["ann"]["token"],
        },
    )
    assert r.status_code == 200, r.text

    for old_id in (alice["id"], h["ann"]["id"]):
        view = c.get(f"/holders/{old_id}").json()
        assert view["current_account_id"] == h["cat"]["id"]
        assert view["status"] == "merged"
    # the item alice originally owned is now cat's
    assert c.get("/collectibles/al1").json()["owner"]["id"] == h["cat"]["id"]
    assert current_holder(c, "al1") == h["cat"]["id"]


def test_merge_leaves_unrelated_proposals_requests_and_reservations_alone(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    # An unrelated proposal with an active reservation must not be touched.
    p2 = create_proposal(
        c,
        token(world, "ben"),
        cycle((h["ben"]["id"], "b1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        expires_at="2026-11-26T11:00:00Z",
    ).json()["id"]
    assert confirm(c, token(world, "cat"), p2).status_code == 200
    assert confirm(c, token(world, "dan"), p2).status_code == 200

    before = c.get(f"/proposals/{p2}").json()

    assert merge(c, "ann", "alice", h).status_code == 200

    after = c.get(f"/proposals/{p2}").json()
    assert after["status"] == "open"
    assert after["expires_at"] == before["expires_at"]  # no re-timing
    assert after["confirmed_count"] == 2
    assert c.get("/collectibles/c1").json()["can_be_confirmed_for_other_proposal"] is False

    # The unrelated proposal can still complete normally afterwards.
    assert confirm(c, token(world, "ben"), p2).status_code == 200
    assert c.get(f"/proposals/{p2}").json()["status"] == "settled"


def test_merged_profile_cannot_be_named_in_new_business(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    assert merge(c, "ann", "alice", h).status_code == 200

    # cannot be a proposal participant
    r = create_proposal(
        c,
        token(world, "ben"),
        cycle((h["ben"]["id"], "b1"), (h["cat"]["id"], "c1"), (second["id"], "al1")),
        ttl_seconds=3600,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLDER_MERGED"

    # cannot be a loan recipient
    r = offer_loan(c, token(world, "cat"), "c1", second["id"], ttl_seconds=60)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLDER_MERGED"

    # its token cannot accept a pending handoff
    good = offer_loan(c, token(world, "cat"), "c1", h["dan"]["id"], ttl_seconds=60)
    assert good.status_code == 201
    r = accept_offer(c, second["token"], good.json()["id"])
    assert r.status_code == 403


def test_historical_participant_ids_are_not_rewritten(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al2", "alice 的旧书")

    # settle a swap involving the duplicate profile and ben/cat
    pid = create_proposal(
        c,
        second["token"],
        cycle((second["id"], "al2"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
        ttl_seconds=3600,
    ).json()["id"]
    for name in ("ben", "cat"):
        assert confirm(c, token(world, name), pid).status_code == 200
    assert confirm(c, second["token"], pid).status_code == 200
    assert c.get(f"/proposals/{pid}").json()["status"] == "settled"

    history_before = c.get("/collectibles/al2/history").json()
    transfers_before = history_before["transfers"]
    assert transfers_before[0]["from_holder"] == second["id"]

    assert merge(c, "ann", "alice", h).status_code == 200

    history_after = c.get("/collectibles/al2/history").json()
    # historical party ids are byte-for-byte unchanged; only the account
    # annotation (who is effective now) moved to the kept account
    assert history_after["transfers"][0]["from_holder"] == second["id"]
    assert history_after["transfers"][0]["to_holder"] == (
        history_before["transfers"][0]["to_holder"]
    )
    assert history_after["transfers"][0]["from_account_id"] == h["ann"]["id"]
    assert history_before["transfers"][0]["from_account_id"] == second["id"]
    # a settled swap already moved al2 (receive order: cat receives it); the
    # merge does not rewrite that, and the historical participant is annotated
    assert history_after["current_holder"] == h["cat"]["id"]
    assert history_after["owner_profile_id"] == h["cat"]["id"]
    # the settled proposal keeps the historical participant id, annotated
    pv = c.get(f"/proposals/{pid}").json()
    part = next(p for p in pv["participants"] if p["holder_id"] == second["id"])
    assert part["current_account_id"] == h["ann"]["id"]


def test_merge_voids_offer_to_kept_account_that_becomes_burdened_borrower(world):
    """Chain: cat -> duplicate(M) -> dan.  dan has a pending offer to the kept
    account (ann).  Before the merge ann is not a borrower in that chain; the
    merge resolves M's outstanding segment to ann, so the pending offer would
    lend to an already-burdened borrower and is voided."""
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)  # duplicate profile M

    make_item(c, token(world, "cat"), "c5", "cat 藏品")
    o = offer_loan(c, token(world, "cat"), "c5", second["id"], ttl_seconds=7200).json()
    accept_offer(c, second["token"], o["id"])
    o = offer_loan(c, second["token"], "c5", h["dan"]["id"], ttl_seconds=3600).json()
    accept_offer(c, token(world, "dan"), o["id"])
    # dan is custodian and offers c5 to the kept account ann (not yet burdened)
    pending = offer_loan(c, token(world, "dan"), "c5", h["ann"]["id"], ttl_seconds=1800)
    assert pending.status_code == 201, pending.text

    # merge M into ann (keep ann): ann now owes M's outstanding segment
    assert merge(c, "ann", "alice", h).status_code == 200

    offers = {o["id"]: o for o in c.get("/loans/offers").json()}
    voided = offers[pending.json()["id"]]
    assert voided["status"] == "void"
    assert voided["void_reason"] == "BORROWER_ALREADY_IN_CHAIN"
    # the chain itself is unchanged: both segments, and the offer cannot revive
    chain = loan_chain(c, "c5")
    assert chain["obligation_count"] == 2
    assert [x["borrower_account_id"] for x in chain["obligations"]] == [
        h["ann"]["id"], h["dan"]["id"]
    ]
    r = accept_offer(c, token(world, "ann"), pending.json()["id"])
    assert r.status_code == 409


def test_merge_leaves_offer_to_unburdened_profile_pending(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    assert merge(c, "ann", "alice", h).status_code == 200

    # a fresh handoff to the kept account on a fresh chain survives and works
    o = offer_loan(c, token(world, "ben"), "b1", h["ann"]["id"], ttl_seconds=3600)
    assert o.status_code == 201, o.text
    r = accept_offer(c, token(world, "ann"), o.json()["id"])
    assert r.status_code == 200, r.text


def test_merge_does_not_touch_loan_rows_deadlines_recall_or_transfers(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    o = offer_loan(c, second["token"], "al1", h["ben"]["id"], ttl_seconds=3600).json()
    loan = accept_offer(c, token(world, "ben"), o["id"]).json()
    # the duplicate (as owner) recalls; recall must survive the merge
    assert recall(c, second["token"], loan["id"]).status_code == 200
    before = c.get("/collectibles/al1/loans").json()
    before_recalled = before["obligations"][0]["recalled_at"]

    db = world["app"].state.db_path

    def counts():
        conn = sqlite3.connect(db)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM loans").fetchone()[0],
            )
        finally:
            conn.close()

    transfers_before, loans_before = counts()
    assert merge(c, "ann", "alice", h).status_code == 200
    transfers_after, loans_after = counts()
    # no swap-like transfer and no loan segment added or removed
    assert transfers_after == transfers_before
    assert loans_after == loans_before

    after = c.get("/collectibles/al1/loans").json()
    seg = after["obligations"][0]
    # recall preserved, deadlines unchanged, still frozen, still no physical move
    assert seg["recalled_at"] == before_recalled
    assert seg["due_at"] == before["obligations"][0]["due_at"]
    assert after["frozen"] is True
    assert after["custodian"]["id"] == h["ben"]["id"]
    assert after["owner"]["id"] == h["ann"]["id"]


# --------------------------------------------------------------------------- #
# Persistence + linearization
# --------------------------------------------------------------------------- #


def test_merge_survives_restart(world, tmp_path):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")
    assert merge(c, "ann", "alice", h).status_code == 200
    db_path = world["app"].state.db_path

    app2 = create_app(db_path=db_path, clock=Clock(mode="fixed", now=world["clock"].now()))
    with TestClient(app2) as c2:
        assert c2.get(f"/holders/{second['id']}").json()["current_account_id"] == h["ann"]["id"]
        assert c2.get("/collectibles/al1").json()["owner"]["id"] == h["ann"]["id"]
        r = c2.post(
            "/collectibles",
            json={"id": "zz", "name": "π"},
            headers={"X-Holder-Token": second["token"]},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "HOLDER_MERGED"


def _invariants(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        # merge graph is a forest: each merged row resolves to an active row
        rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM holders")}
        for hid, row in rows.items():
            seen = set()
            cur = hid
            while rows[cur]["merged_into"] is not None:
                assert cur not in seen, "merge cycle"
                seen.add(cur)
                cur = rows[cur]["merged_into"]
            assert rows[cur]["status"] == "active"
        # no merged holder owns an item or participates in an open proposal
        for r in conn.execute("SELECT id, holder_id FROM collectibles"):
            assert rows[r["holder_id"]]["status"] == "active", r["id"]
        for r in conn.execute(
            "SELECT pa.holder_id FROM participants pa JOIN proposals p "
            "ON p.id = pa.proposal_id WHERE p.status = 'open'"
        ):
            assert rows[r["holder_id"]]["status"] == "active"
        # every merge row has a unique merged profile
        merged_ids = [
            r["merged_holder_id"]
            for r in conn.execute("SELECT merged_holder_id FROM holder_merges")
        ]
        assert len(merged_ids) == len(set(merged_ids))
    finally:
        conn.close()


def test_concurrent_merges_of_same_profile_write_legal_state(world):
    c = world["client"]
    h = world["holders"]
    second = two_accounts(world)
    make_item(c, second["token"], "al1", "第二账户藏品")

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def do_merge(keep_name):
        barrier.wait()
        r = merge(c, keep_name, "alice", h)
        with lock:
            results.append((keep_name, r.status_code, r.json()))

    threads = [
        threading.Thread(target=do_merge, args=("ann",)),
        threading.Thread(target=do_merge, args=("ben",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = sorted(s for _, s, _ in results)
    assert statuses == [200, 401] or statuses == [200, 403] or statuses == [200, 409], results

    db_path = world["app"].state.db_path
    _invariants(db_path)
    # exactly one merge of the profile is recorded; exactly one winner keeps it
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        merges = conn.execute(
            "SELECT * FROM holder_merges WHERE merged_holder_id = ?", (second["id"],)
        ).fetchall()
    finally:
        conn.close()
    assert len(merges) == 1
    # the resolved account is whichever merge actually committed
    info = c.get(f"/holders/{second['id']}").json()
    assert info["current_account_id"] == merges[0]["keep_holder_id"]
    assert c.get("/collectibles/al1").json()["owner"]["id"] == merges[0]["keep_holder_id"]


def test_merge_races_with_settlement_never_leaves_half_merged_state(world):
    c = world["client"]
    h = world["holders"]
    # alice holds a2 (created below); ann holds a1
    alice = make_holder(c, "alice")
    world["holders"]["alice"] = alice
    make_item(c, alice["token"], "al1", "alice 藏品")

    # A cycle that settles at the same moment as the merge.
    pid = create_proposal(
        c,
        token(world, "ben"),
        cycle((h["ben"]["id"], "b1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
        ttl_seconds=3600,
    ).json()["id"]
    assert confirm(c, token(world, "ben"), pid).status_code == 200
    assert confirm(c, token(world, "cat"), pid).status_code == 200

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def do_confirm():
        barrier.wait()
        r = confirm(c, token(world, "dan"), pid)
        with lock:
            results.append(("confirm", r.status_code))

    def do_merge():
        barrier.wait()
        r = merge(c, "ann", "alice", h)
        with lock:
            results.append(("merge", r.status_code))

    threads = [threading.Thread(target=do_confirm), threading.Thread(target=do_merge)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert ("merge", 200) in results
    _invariants(world["app"].state.db_path)
    # the profile is fully merged: no partial state where its token still works
    r = c.post(
        "/collectibles",
        json={"id": "q", "name": "x"},
        headers={"X-Holder-Token": alice["token"]},
    )
    assert r.status_code == 403
    # all of alice's former items belong to ann, and the settlement still
    # produced a consistent set of owners
    assert c.get("/collectibles/al1").json()["owner"]["id"] == h["ann"]["id"]
    final = c.get(f"/proposals/{pid}").json()
    assert final["status"] in {"settled", "invalidated"}
    if final["status"] == "settled":
        owners = {x["item_id"]: x["holder_id"] for x in final["outcome"]["final_holders"]}
        for item_id, holder in owners.items():
            assert c.get(f"/collectibles/{item_id}").json()["holder"]["id"] == holder
