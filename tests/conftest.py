from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.clock import Clock, iso, parse_epoch  # noqa: E402
from app.main import create_app  # noqa: E402

T0 = iso(parse_epoch("2026-11-26T10:00:00Z"))
T0_EPOCH = parse_epoch("2026-11-26T10:00:00Z")


@pytest.fixture()
def ctx(tmp_path):
    app = create_app(db_path=str(tmp_path / "swap.db"), clock=Clock(mode="fixed", now=T0_EPOCH))
    with TestClient(app) as client:
        yield {"app": app, "client": client, "clock": app.state.clock}


def make_holder(client: TestClient, name: str) -> dict:
    r = client.post("/holders", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def make_item(client: TestClient, token: str, item_id: str, name: str | None = None) -> dict:
    r = client.post(
        "/collectibles",
        json={"id": item_id, "name": name or item_id},
        headers={"X-Holder-Token": token},
    )
    assert r.status_code == 201, r.text
    return r.json()


def create_proposal(client, proposer_token, cycle, expires_at=None, ttl_seconds=None):
    body = {"cycle": cycle}
    if expires_at is not None:
        body["expires_at"] = expires_at
    if ttl_seconds is not None:
        body["ttl_seconds"] = ttl_seconds
    return client.post(
        "/proposals", json=body, headers={"X-Holder-Token": proposer_token}
    )


def confirm(client, token, pid):
    return client.post(f"/proposals/{pid}/confirm", headers={"X-Holder-Token": token})


@pytest.fixture()
def world(ctx):
    """Five holders with a handful of items, plus a few intersecting cycles."""
    c = ctx["client"]
    holders = {n: make_holder(c, n) for n in ["ann", "ben", "cat", "dan", "eve", "zed"]}
    items = {
        "a1": make_item(c, holders["ann"]["token"], "a1", "青瓷瓶"),
        "a2": make_item(c, holders["ann"]["token"], "a2", "铜镜"),
        "b1": make_item(c, holders["ben"]["token"], "b1", "木雕"),
        "c1": make_item(c, holders["cat"]["token"], "c1", "旧书"),
        "d1": make_item(c, holders["dan"]["token"], "d1", "邮票册"),
        "e1": make_item(c, holders["eve"]["token"], "e1", "银饰"),
    }
    ctx["holders"] = holders
    ctx["items"] = items
    return ctx


def cycle(*pairs):
    return [{"holder_id": h, "item_id": i} for h, i in pairs]


def holder_id(world, name):
    return world["holders"][name]["id"]


def token(world, name):
    return world["holders"][name]["token"]


def current_holder(client, item):
    r = client.get(f"/collectibles/{item}")
    assert r.status_code == 200, r.text
    return r.json()["holder"]["id"]


# -- touring-loan helpers --------------------------------------------------- #


def offer_loan(client, token, item_id, to_holder_id, expires_at=None, ttl_seconds=None):
    body = {"item_id": item_id, "to_holder_id": to_holder_id}
    if expires_at is not None:
        body["expires_at"] = expires_at
    if ttl_seconds is not None:
        body["ttl_seconds"] = ttl_seconds
    return client.post("/loans/offers", json=body, headers={"X-Holder-Token": token})


def accept_offer(client, token, offer_id):
    return client.post(
        f"/loans/offers/{offer_id}/accept", headers={"X-Holder-Token": token}
    )


def recall(client, token, loan_id):
    return client.post(f"/loans/{loan_id}/recall", headers={"X-Holder-Token": token})


def request_return(client, token, loan_id):
    return client.post(
        f"/loans/{loan_id}/return-requests", headers={"X-Holder-Token": token}
    )


def accept_return(client, token, request_id):
    return client.post(
        f"/loans/return-requests/{request_id}/accept",
        headers={"X-Holder-Token": token},
    )


def loan_chain(client, item_id):
    r = client.get(f"/collectibles/{item_id}/loans")
    assert r.status_code == 200, r.text
    return r.json()


# -- guarantee-points helpers ---------------------------------------------- #


def make_trustee(client, name="director", token=None):
    headers = {"X-Trustee-Token": token} if token else {}
    r = client.post("/trustees", json={"name": name}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def grant_points(client, trustee_token, holder_id, amount, reference):
    return client.post(
        "/points/grants",
        json={"holder_id": holder_id, "amount": amount, "reference": reference},
        headers={"X-Trustee-Token": trustee_token},
    )


def my_points(client, token):
    r = client.get("/points/me", headers={"X-Holder-Token": token})
    assert r.status_code == 200, r.text
    return r.json()


def offer_loan_guaranteed(
    client, token, item_id, to_holder_id, guarantee_amount, ttl_seconds=3600
):
    return client.post(
        "/loans/offers",
        json={
            "item_id": item_id,
            "to_holder_id": to_holder_id,
            "ttl_seconds": ttl_seconds,
            "guarantee_amount": guarantee_amount,
        },
        headers={"X-Holder-Token": token},
    )


def file_claim(client, token, loan_id, amount, description="发现损坏"):
    return client.post(
        f"/loans/{loan_id}/claims",
        json={"amount": amount, "description": description},
        headers={"X-Holder-Token": token},
    )


def decide_claim(client, trustee_token, claim_id, decision, approved_amount=None, note=None):
    body: dict = {"decision": decision}
    if approved_amount is not None:
        body["approved_amount"] = approved_amount
    if note is not None:
        body["note"] = note
    return client.post(
        f"/claims/{claim_id}/decision",
        json=body,
        headers={"X-Trustee-Token": trustee_token},
    )


def guarantee_view(client, loan_id, holder_token=None, trustee_token=None):
    headers = {}
    if holder_token:
        headers["X-Holder-Token"] = holder_token
    if trustee_token:
        headers["X-Trustee-Token"] = trustee_token
    return client.get(f"/loans/{loan_id}/guarantee", headers=headers)
