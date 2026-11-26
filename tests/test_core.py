"""Core happy-path and validation tests."""

from __future__ import annotations

from .conftest import confirm, create_proposal, current_holder, cycle, holder_id, token


def test_cycle_settles_atomically_at_fixed_clock(world):
    c = world["client"]
    h = world["holders"]

    p = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    )
    assert p.status_code == 201, p.text
    pid = p.json()["id"]
    assert p.json()["expires_at"] is not None
    assert [e["to_holder"] for e in p.json()["cycle"]] == [
        h["cat"]["id"],
        h["ann"]["id"],
        h["ben"]["id"],
    ]
    # the participant order is receive order: ann receives b1, ben receives c1, cat receives a1
    parts = p.json()["participants"]
    assert [(x["holder_id"], x["receives_item_id"]) for x in parts] == [
        (h["ann"]["id"], "b1"),
        (h["ben"]["id"], "c1"),
        (h["cat"]["id"], "a1"),
    ]

    r = confirm(c, token(world, "ann"), pid)
    assert r.status_code == 200, r.text
    assert r.json()["confirmed_count"] == 1
    # held item still shows the original holder, but is flagged as unavailable
    item = c.get("/collectibles/a1").json()
    assert item["holder"]["id"] == h["ann"]["id"]
    assert item["pending_confirmation"]["proposal_id"] == pid
    assert item["can_be_confirmed_for_other_proposal"] is False

    assert confirm(c, token(world, "ben"), pid).status_code == 200
    assert confirm(c, token(world, "cat"), pid).status_code == 200

    final = c.get(f"/proposals/{pid}").json()
    assert final["status"] == "settled"
    assert final["confirmed_count"] == 3
    assert final["outcome"]["final_holders"] == [
        {"item_id": "a1", "holder_id": h["cat"]["id"], "holder_name": "cat"},
        {"item_id": "b1", "holder_id": h["ann"]["id"], "holder_name": "ann"},
        {"item_id": "c1", "holder_id": h["ben"]["id"], "holder_name": "ben"},
    ]
    # everything moved, nothing was left behind
    assert current_holder(c, "a1") == h["cat"]["id"]
    assert current_holder(c, "b1") == h["ann"]["id"]
    assert current_holder(c, "c1") == h["ben"]["id"]
    # a settled proposal cannot be withdrawn
    r = c.post(f"/proposals/{pid}/withdraw", headers={"X-Holder-Token": token(world, "ben")})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PROPOSAL_CLOSED"
    assert r.json()["error"]["proposal"]["status"] == "settled"


def test_cycle_requires_three_distinct_holders(world):
    c = world["client"]
    h = world["holders"]
    r = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1")),
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "CYCLE_TOO_SHORT"

    r = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ann"]["id"], "a2"), (h["ben"]["id"], "b1")),
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "DUPLICATE_HOLDER"

    r = create_proposal(
        c,
        token(world, "zed"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "PROPOSER_NOT_IN_CYCLE"


def test_proposal_rejected_if_item_not_held_by_listed_holder(world):
    c = world["client"]
    h = world["holders"]
    r = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "d1")),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_CURRENT_HOLDER"


def test_cannot_confirm_for_someone_else(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    r = confirm(c, token(world, "zed"), pid)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_PARTICIPANT"
    # participant token A cannot confirm the item belonging to participant B
    r = confirm(c, token(world, "ann"), pid)
    assert r.status_code == 200


def test_reject_releases_all_confirmations(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    assert confirm(c, token(world, "ben"), pid).status_code == 200

    # a non-confirmed participant rejects: whole proposal closes
    r = c.post(f"/proposals/{pid}/reject", headers={"X-Holder-Token": token(world, "cat")})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "rejected"
    assert all(cf["active"] is False for cf in body["confirmations"])
    assert all(p["confirmation_active"] is False for p in body["participants"])

    # items are immediately available for other proposals again
    for item in ("a1", "b1", "c1"):
        view = c.get(f"/collectibles/{item}").json()
        assert view["pending_confirmation"] is None
        assert view["can_be_confirmed_for_other_proposal"] is True

    # and nobody received anything
    assert current_holder(c, "a1") == h["ann"]["id"]


def test_withdraw_only_for_own_confirmation(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200

    r = c.post(f"/proposals/{pid}/withdraw", headers={"X-Holder-Token": token(world, "ben")})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_CONFIRMED"

    r = c.post(f"/proposals/{pid}/withdraw", headers={"X-Holder-Token": token(world, "ann")})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"
    assert r.json()["outcome"]["code"] == "WITHDRAWN_BY_CONFIRMER"


def test_deadline_makes_proposal_expired_and_confirmations_unusable(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
        expires_at="2026-11-26T10:05:00Z",
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200

    world["clock"].advance(301)  # now past the deadline
    r = confirm(c, token(world, "ben"), pid)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PROPOSAL_CLOSED"
    assert r.json()["error"]["proposal"]["status"] == "expired"

    view = c.get(f"/proposals/{pid}").json()
    assert view["status"] == "expired"
    assert view["outcome"]["code"] == "DEADLINE_REACHED"
    # the deadline sweep must have released the confirmed item
    assert c.get("/collectibles/a1").json()["can_be_confirmed_for_other_proposal"] is True


def test_reading_after_deadline_does_not_report_stale_confirmation(world):
    c = world["client"]
    h = world["holders"]
    pid = create_proposal(
        c,
        token(world, "ann"),
        cycle((h["ann"]["id"], "a1"), (h["ben"]["id"], "b1"), (h["cat"]["id"], "c1")),
        expires_at="2026-11-26T10:01:00Z",
    ).json()["id"]
    assert confirm(c, token(world, "ann"), pid).status_code == 200
    world["clock"].advance(61)

    # a plain read must finalise the deadline first
    view = c.get(f"/proposals/{pid}").json()
    assert view["status"] == "expired"
    assert view["confirmed_count"] == 0
    assert view["participants"][0]["confirmation_active"] is False
    assert view["participants"][0]["released_at"] is not None
