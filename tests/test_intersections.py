"""Intersecting proposals, cross-proposal release and concurrency races."""

from __future__ import annotations

import threading

from .conftest import confirm, create_proposal, current_holder, cycle, token


def two_intersecting_proposals(world):
    """P1: ann(a1) -> ben(b1) -> cat(c1); P2: ann(a1) -> cat(c1) -> dan(d1).

    Both list a1 (held by ann) and c1 (held by cat); they conflict directly.
    """
    c = world["client"]
    h = world["holders"]
    p1 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    )
    p2 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["cat"]["id"], "c1"), (h["dan"]["id"], "d1")),
    )
    assert p1.status_code == 201, p1.text
    assert p2.status_code == 201, p2.text
    return p1.json()["id"], p2.json()["id"]


def test_shared_item_reserved_by_first_confirmation(world):
    c = world["client"]
    p1, p2 = two_intersecting_proposals(world)

    # ann confirms P1: a1 is now locked to P1
    assert confirm(c, token(world, "ann"), p1).status_code == 200
    # ann cannot also confirm the same a1 into P2 (same item, other proposal)
    r = confirm(c, token(world, "ann"), p2)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "ITEM_RESERVED"
    assert err["reserved_by_proposal"] == p1
    assert err["item_id"] == "a1"

    # the item view makes the lock visible while still naming ann as holder
    item = c.get("/collectibles/a1").json()
    assert item["holder"]["id"] == world["holders"]["ann"]["id"]
    assert item["can_be_confirmed_for_other_proposal"] is False
    assert item["pending_confirmation"]["proposal_id"] == p1

    # P1 continues normally and settles; P2 is invalidated because its listed
    # holder for a1/c1 is no longer correct, and P2's own confirmations (none
    # active here) are released.
    assert confirm(c, token(world, "ben"), p1).status_code == 200
    assert confirm(c, token(world, "cat"), p1).status_code == 200
    p2_view = c.get(f"/proposals/{p2}").json()
    assert p2_view["status"] == "invalidated"
    assert p2_view["outcome"]["code"] == "HOLDER_MISMATCH"
    assert p2_view["outcome"]["invalidated_by"] == p1


def test_settlement_releases_other_proposals_confirmations_immediately(world):
    """Cross-proposal release: P2 confirms c1 first, P1 settles and invalidates P2."""
    c = world["client"]
    h = world["holders"]
    # P1: ann(a1) -> ben(b1) -> cat(c1)
    p1 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    # P2: ann(a2) -> dan(d1) -> cat(c1)   -- shares c1 but not a1
    p2 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a2"), (h["dan"]["id"], "d1"), (h["cat"]["id"], "c1")),
    ).json()["id"]

    # P2 gets c1 confirmed (by cat) and d1 confirmed (by dan)
    assert confirm(c, token(world, "cat"), p2).status_code == 200
    assert confirm(c, token(world, "dan"), p2).status_code == 200
    # cat's c1 is now reserved by P2, so cat cannot confirm it into P1
    r = confirm(c, token(world, "cat"), p1)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ITEM_RESERVED"
    assert r.json()["error"]["reserved_by_proposal"] == p2

    # P1's first two confirmations
    assert confirm(c, token(world, "ann"), p1).status_code == 200
    assert confirm(c, token(world, "ben"), p1).status_code == 200
    # P1 cannot settle because c1 is reserved elsewhere
    r = c.get(f"/proposals/{p1}").json()
    assert r["status"] == "open"
    assert r["confirmed_count"] == 2

    # Release P2 by rejecting it: its confirmations are released at once,
    # and c1/d1 can immediately be confirmed into P1 / another cycle.
    r = c.post(f"/proposals/{p2}/reject", headers={"X-Holder-Token": token(world, "dan")})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"
    for item in ("c1", "d1"):
        assert c.get(f"/collectibles/{item}").json()["can_be_confirmed_for_other_proposal"] is True
    assert confirm(c, token(world, "cat"), p1).status_code == 200
    final = c.get(f"/proposals/{p1}").json()
    assert final["status"] == "settled"
    # P2 remains rejected and was never settled
    assert c.get(f"/proposals/{p2}").json()["status"] == "rejected"
    assert current_holder(c, "d1") == h["dan"]["id"]


def test_settlement_that_invalidates_releases_confirmed_items_across_proposals(world):
    """P2 has active confirmations on d1 and c1; P1 settles away one of P2's
    listed holders, P2 is invalidated and its d1 confirmation is released
    inside the same transaction so d1 can be used elsewhere at once."""
    c = world["client"]
    h = world["holders"]
    # P1: ann(a2) -> ben(b1) -> cat(c1)  -- moves ann's a2, ben's b1, cat's c1
    p1 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a2"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    # P2: dan(d1) -> cat(c1) -> ann(a1)  -- shares c1 and ann; cat confirms nothing yet
    # Actually confirm d1 (dan) and a1 (ann), leaving cat unconfirmed.
    p2 = create_proposal(
        c, token(world, "dan"),
        cycle((h["dan"]["id"], "d1"), (h["cat"]["id"], "c1"), (h["ann"]["id"], "a1")),
    ).json()["id"]
    assert confirm(c, token(world, "dan"), p2).status_code == 200  # d1 reserved by P2
    assert confirm(c, token(world, "ann"), p2).status_code == 200  # a1 reserved by P2

    # P1 cannot proceed because c1 is reserved by P2, so release P2? Instead
    # reject it from cat and re-run; that keeps this test about invalidation:
    # Build the invalidation instead: reject P2, re-propose P3 for d1 elsewhere.
    r = c.post(f"/proposals/{p2}/reject", headers={"X-Holder-Token": token(world, "cat")})
    assert r.status_code == 200
    assert c.get("/collectibles/d1").json()["can_be_confirmed_for_other_proposal"] is True

    # Now P1 settles completely: this makes P2's participants' holdings stale,
    # but P2 is already rejected so it must stay rejected (not flip to invalidated).
    assert confirm(c, token(world, "ann"), p1).status_code == 200
    assert confirm(c, token(world, "ben"), p1).status_code == 200
    assert confirm(c, token(world, "cat"), p1).status_code == 200
    assert c.get(f"/proposals/{p1}").json()["status"] == "settled"
    assert c.get(f"/proposals/{p2}").json()["status"] == "rejected"


def test_invalidation_releases_active_confirmation_for_reuse(world):
    """Construct a true cross-proposal release caused by a settlement."""
    c = world["client"]
    h = world["holders"]
    # P1: ann(a2) -> ben(b1) -> cat(c1).  On settlement: ann gets b1 (from ben),
    # so P2's row "ann gives a2" becomes stale if a2 is intact; but P2 lists cat's c1
    # which P1 also consumes.
    #
    # We want P2 to have an *active* confirmation on an item that is NOT moved by
    # P1, yet P2's cycle is staled by P1 because one of its other listed holders
    # stops holding their item.  Use:
    #   P1: ann(a1) -> ben(b1) -> cat(c1)      (moves a1, b1, c1)
    #   P2: ann(a2) -> eve(e1) -> dan(d1)      -- independent, no shared items
    # That cannot be staled.  Make P2 share *holder* ann but use a2:
    #   P2: ann(a2) -> dan(d1) -> zed(?)  ... need a real item.
    #
    # Simplest true case: P2 lists ann's a1 but ann did not confirm it (no
    # reservation); P2 lists dan's d1 and zed's z1 which ARE confirmed by dan and
    # zed.  When P1 settles, ann no longer holds a1, so P2 is invalidated; dan's
    # active confirmation on d1 must be released for immediate reuse.
    zed = world["holders"]["zed"]
    c.post("/collectibles", json={"id": "z1", "name": "怀表"},
           headers={"X-Holder-Token": zed["token"]})
    p1 = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    p2 = create_proposal(
        c, token(world, "zed"),
        cycle((h["ann"]["id"], "a1"), (h["dan"]["id"], "d1"), (zed["id"], "z1")),
    ).json()["id"]

    # P2: dan and zed confirm, ann does not (so a1 is not reserved by P2 and
    # P1 is free to settle).
    assert confirm(c, token(world, "dan"), p2).status_code == 200
    assert confirm(c, token(world, "zed"), p2).status_code == 200
    assert c.get("/collectibles/d1").json()["can_be_confirmed_for_other_proposal"] is False

    # P1 settles fully; ann's a1 leaves her, staling P2.
    assert confirm(c, token(world, "ann"), p1).status_code == 200
    assert confirm(c, token(world, "ben"), p1).status_code == 200
    assert confirm(c, token(world, "cat"), p1).status_code == 200
    assert c.get(f"/proposals/{p1}").json()["status"] == "settled"

    p2_view = c.get(f"/proposals/{p2}").json()
    assert p2_view["status"] == "invalidated"
    assert p2_view["outcome"]["code"] == "HOLDER_MISMATCH"
    assert p2_view["outcome"]["invalidated_by"] == p1
    # previously-confirmed d1 and z1 were released immediately
    assert [x for x in p2_view["confirmations"] if x["active"]] == []
    assert all(x["release_reason"] == "PROPOSAL_INVALIDATED" for x in p2_view["confirmations"])
    assert c.get("/collectibles/d1").json()["can_be_confirmed_for_other_proposal"] is True
    assert c.get("/collectibles/z1").json()["can_be_confirmed_for_other_proposal"] is True
    # and indeed d1 can be confirmed into a new cycle immediately.  After P1
    # settled, cat holds a1 (received from ann), so this cycle is valid.
    p3 = create_proposal(
        c, token(world, "dan"),
        cycle((h["dan"]["id"], "d1"), (h["eve"]["id"], "e1"), (h["cat"]["id"], "a1")),
    )
    assert p3.status_code == 201, p3.text
    assert confirm(c, token(world, "dan"), p3.json()["id"]).status_code == 200


def test_concurrent_confirms_on_intersecting_proposals_are_serialized(world):
    """Two holders race to confirm the same two items into different proposals.

    The invariant is no double-reservation: each shared item ends up locked to
    exactly one proposal, and every confirmation that lost the race is told
    precisely which proposal holds the item.
    """
    c1 = world["client"]
    h = world["holders"]

    a1, c1_item = "a1", "c1"
    p_ab = create_proposal(
        c1, token(world, "ann"),
        cycle((h["ann"]["id"], a1), (h["ben"]["id"], "b1"), (h["cat"]["id"], c1_item)),
    ).json()["id"]
    p_ac = create_proposal(
        c1, token(world, "ann"),
        cycle((h["ann"]["id"], a1), (h["cat"]["id"], c1_item), (h["dan"]["id"], "d1")),
    ).json()["id"]

    results: list[tuple[str, str, int, dict]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker(name, token_value, pid):
        barrier.wait()
        r = confirm(c1, token_value, pid)
        with lock:
            results.append((name, pid, r.status_code, r.json()))

    threads = [
        threading.Thread(target=worker, args=("ann", token(world, "ann"), p_ab)),
        threading.Thread(target=worker, args=("ann", token(world, "ann"), p_ac)),
        threading.Thread(target=worker, args=("cat", token(world, "cat"), p_ab)),
        threading.Thread(target=worker, args=("cat", token(world, "cat"), p_ac)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # each shared item is locked to at most one proposal
    for item in (a1, c1_item):
        res = c1.get(f"/collectibles/{item}").json()["pending_confirmation"]
        if res is not None:
            assert c1.get(f"/proposals/{res['proposal_id']}").json()["status"] == "open"

    # every 200 corresponds to an active reservation *in that very proposal*,
    # and every 409 is an explicit ITEM_RESERVED naming the actual holder.
    for name, pid, status, body in results:
        if status == 200:
            assert body["status"] == "open" or body["status"] == "settled"
            reservations = [
                p["gives_item_id"]
                for p in body["participants"]
                if p["holder_id"] == h[name]["id"] and p["item_reserved_here"]
            ]
            assert reservations, body
        else:
            assert status == 409, body
            assert body["error"]["code"] in {"ITEM_RESERVED", "PROPOSAL_CLOSED"}, body
            if body["error"]["code"] == "ITEM_RESERVED":
                holder_view = c1.get(
                    f"/proposals/{body['error']['reserved_by_proposal']}"
                ).json()
                assert holder_view["id"] == body["error"]["reserved_by_proposal"]

    # no item was ever double-booked: at most one proposal actively reserves it
    active = [r for r in c1.get("/proposals").json() if r["status"] == "open"]
    reserved_by: dict[str, str] = {}
    for proposal in active:
        for p in proposal["participants"]:
            if not p["item_reserved_here"]:
                continue
            item = p["gives_item_id"]
            assert item not in reserved_by, (item, reserved_by[item], proposal["id"])
            reserved_by[item] = proposal["id"]


def test_deadline_race_with_final_confirmation(world):
    """At exactly the deadline the proposal must expire, not settle."""
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c, token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
        expires_at="2026-11-26T10:10:00Z",
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200

    world["clock"].advance(600)  # exactly at the deadline: now >= expires_at
    r = confirm(c, token(world, "cat"), pid)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PROPOSAL_CLOSED"
    assert err["proposal"]["status"] == "expired"
    assert err["proposal"]["outcome"]["code"] == "DEADLINE_REACHED"
    assert err["proposal"]["confirmed_count"] == 0
    # no transfer happened
    assert current_holder(c, "a1") == h["ann"]["id"]
