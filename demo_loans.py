#!/usr/bin/env python3
"""End-to-end demonstration of the touring-loan (巡回借展) feature.

Run the server first (see README), then:

    .venv/bin/python demo_loans.py [BASE_URL]

The script drives a *real* HTTP server, pins the clock through the clock API,
and walks through: root loan -> re-loan chain -> queries (who holds it, every
outstanding obligation, next handoff) -> invitation expiry / supersession ->
recall freeze -> segment-by-segment returns -> a swap settlement while an item
is on loan (rights follow ownership) -> a real concurrent-acceptance race.
"""

from __future__ import annotations

import json
import sys
import threading

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, token: str | None = None, **kwargs):
    headers = {"X-Holder-Token": token} if token else {}
    r = httpx.request(method, BASE + path, headers=headers, timeout=10, **kwargs)
    try:
        body = r.json()
    except ValueError:
        body = r.text
    return r.status_code, body


def show(label: str, status: int, body) -> None:
    print(f"\n=== {label} (HTTP {status}) ===")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:3500])


def must(status, body, *ok):
    assert status in ok, (status, body)


def main() -> None:
    st, body = call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:00:00Z"})
    show("固定时钟", st, body)

    holders = {}
    for name in ("ann", "ben", "cat", "dan", "eve"):
        st, body = call("post", "/holders", json={"name": name})
        assert st == 201, body
        holders[name] = body
    tok = {n: h["token"] for n, h in holders.items()}
    hid = {n: h["id"] for n, h in holders.items()}

    for owner, (item_id, item_name) in {
        "ann": ("a1", "青瓷瓶"),
        "cat": ("c1", "旧书"),
        "dan": ("d1", "邮票册"),
    }.items():
        st, body = call(
            "post", "/collectibles", token=tok[owner],
            json={"id": item_id, "name": item_name},
        )
        must(st, body, 201)

    # ---------------------------------------------------------------- #
    # 1. Root loan ann -> ben, then re-loans ben -> cat -> dan
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景一：借出 + 两级转借 + 查询 ##########")

    def lend(frm, to, ttl):
        st, o = call(
            "post", "/loans/offers", token=tok[frm],
            json={"item_id": "a1", "to_holder_id": hid[to], "ttl_seconds": ttl},
        )
        must(st, o, 201)
        st, loan = call("post", f"/loans/offers/{o['id']}/accept", token=tok[to])
        must(st, loan, 200)
        show(f"{frm} 借给 {to}，{to} 本人接受", st, loan)
        return loan

    l1 = lend("ann", "ben", 3600)
    l2 = lend("ben", "cat", 1800)
    l3 = lend("cat", "dan", 900)

    st, chain = call("get", "/collectibles/a1/loans")
    show("借展链总览：实物在 dan 手里，三段归还责任，下一步还给 cat", st, chain)
    assert chain["owner"]["id"] == hid["ann"]
    assert chain["custodian"]["id"] == hid["dan"]
    assert [o["borrower"]["id"] for o in chain["obligations"]] == [
        hid["ben"], hid["cat"], hid["dan"]
    ]
    assert chain["next_handoff"]["to_holder"]["id"] == hid["cat"]

    # re-loan deadline cannot exceed the parent's
    st, body = call(
        "post", "/loans/offers", token=tok["dan"],
        json={"item_id": "a1", "to_holder_id": hid["eve"], "ttl_seconds": 9999},
    )
    show("转借期限晚于上段（应 422 DEADLINE_EXCEEDS_PARENT）", st, body)
    assert st == 422 and body["error"]["code"] == "DEADLINE_EXCEEDS_PARENT"

    # ---------------------------------------------------------------- #
    # 2. Multiple invitations in one custody period: one wins, others die
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景二：并行邀约只允许一次交接成功 ##########")
    st, o_eve = call(
        "post", "/loans/offers", token=tok["dan"],
        json={"item_id": "a1", "to_holder_id": hid["eve"], "ttl_seconds": 300},
    )
    must(st, o_eve, 201)
    # dan first returns to cat; the offer to eve made in dan's custody period
    # must become unusable afterwards.
    st, rr = call("post", f"/loans/{l3['id']}/return-requests", token=tok["dan"])
    must(st, rr, 201)
    st, done = call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["cat"])
    must(st, done, 200)
    show("dan 把实物还给 cat，逐段结清 l3", st, {"obligation_count": done["obligation_count"]})

    st, body = call("post", f"/loans/offers/{o_eve['id']}/accept", token=tok["eve"])
    show("eve 再接受旧邀约（应 409 OFFER_CLOSED / SUPERSEDED）", st, body)
    assert st == 409 and body["error"]["code"] == "OFFER_CLOSED"

    # ---------------------------------------------------------------- #
    # 3. Offer expiry and overdue freeze (no automatic return)
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景三：到期失效与逾期冻结 ##########")
    # first close the l1/l2 chain so the expiry scenario starts from a clean slate
    st, rr = call("post", f"/loans/{l2['id']}/return-requests", token=tok["cat"])
    must(st, rr, 201)
    call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ben"])
    st, rr = call("post", f"/loans/{l1['id']}/return-requests", token=tok["ben"])
    must(st, rr, 201)
    call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ann"])

    # fresh short-lived root loan so its deadline is easy to cross deterministically
    st, o = call(
        "post", "/loans/offers", token=tok["ann"],
        json={"item_id": "a1", "to_holder_id": hid["ben"], "ttl_seconds": 300},
    )
    must(st, o, 201)
    short_root = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben"])[1]

    st, o = call(
        "post", "/loans/offers", token=tok["ben"],
        json={"item_id": "a1", "to_holder_id": hid["eve"], "ttl_seconds": 120},
    )
    must(st, o, 201)
    call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:03:00Z"})
    st, tick = call("post", "/tick")
    show("时钟越过邀约期限（120s），tick 结算（sweep 幂等，可能已被前序请求结算）", st, tick)
    assert st == 200
    st, body = call("post", f"/loans/offers/{o['id']}/accept", token=tok["eve"])
    show("eve 接受已到期邀约（应 409 OFFER_CLOSED）", st, body)
    assert st == 409 and body["error"]["code"] == "OFFER_CLOSED"

    # advance past the root loan's deadline too
    call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:10:00Z"})
    call("post", "/tick")
    st, chain = call("get", "/collectibles/a1/loans")
    show("逾期后：实物不自动归还，整链冻结，新借出被拒", st, {
        "custodian": chain["custodian"], "frozen": chain["frozen"],
        "obligation_count": chain["obligation_count"],
    })
    assert chain["frozen"] is True and chain["on_loan"] is True
    st, body = call(
        "post", "/loans/offers", token=tok["ben"],
        json={"item_id": "a1", "to_holder_id": hid["dan"], "ttl_seconds": 10},
    )
    assert st == 409 and body["error"]["code"] == "LOAN_CHAIN_FROZEN"

    # returning still works while frozen: the single segment goes back to ann
    st, rr = call("post", f"/loans/{short_root['id']}/return-requests", token=tok["ben"])
    must(st, rr, 201)
    st, done = call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ann"])
    must(st, done, 200)
    show("冻结不影响还物：实物归还 ann，借展结束", st, {
        "on_loan": done["on_loan"], "custodian": done["custodian"],
    })
    assert done["on_loan"] is False

    # ---------------------------------------------------------------- #
    # 4. Recall freezes the subtree but obligations survive
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景四：召回 ##########")
    st, o = call(
        "post", "/loans/offers", token=tok["ann"],
        json={"item_id": "a1", "to_holder_id": hid["ben"], "ttl_seconds": 3600},
    )
    must(st, o, 201)
    root = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben"])[1]
    st, o = call(
        "post", "/loans/offers", token=tok["ben"],
        json={"item_id": "a1", "to_holder_id": hid["cat"], "ttl_seconds": 1800},
    )
    must(st, o, 201)
    call("post", f"/loans/offers/{o['id']}/accept", token=tok["cat"])
    st, recalled = call("post", f"/loans/{root['id']}/recall", token=tok["ann"])
    show("ann 召回根段：整链冻结，责任不消失，仍可还物", st, recalled)
    assert st == 200 and recalled["recalled"] is True
    st, chain = call("get", "/collectibles/a1/loans")
    assert chain["frozen"] is True and chain["obligation_count"] == 2
    # unwind both segments to leave a clean state for the next scenario
    latest = chain["obligations"][-1]
    rr = call("post", f"/loans/{latest['id']}/return-requests", token=tok["cat"])[1]
    call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ben"])
    rr = call("post", f"/loans/{root['id']}/return-requests", token=tok["ben"])[1]
    call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ann"])

    # ---------------------------------------------------------------- #
    # 5. Swap settlement while the item is on loan: rights follow ownership
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景五：借展中交割——只换所有人，不挪实物 ##########")
    call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T12:00:00Z"})
    st, o = call(
        "post", "/loans/offers", token=tok["ann"],
        json={"item_id": "a1", "to_holder_id": hid["ben"], "ttl_seconds": 3600},
    )
    must(st, o, 201)
    root = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben"])[1]
    # ben asks to return; the request is still pending when ownership moves
    stale_rr = call("post", f"/loans/{root['id']}/return-requests", token=tok["ben"])[1]

    # ann(a1) -> cat(c1) -> dan(d1): a1's new owner is dan
    st, p = call(
        "post", "/proposals", token=tok["ann"],
        json={"cycle": [
            {"holder_id": hid["ann"], "item_id": "a1"},
            {"holder_id": hid["cat"], "item_id": "c1"},
            {"holder_id": hid["dan"], "item_id": "d1"},
        ], "ttl_seconds": 3600},
    )
    must(st, p, 201)
    for name in ("ann", "cat", "dan"):
        st, body = call("post", f"/proposals/{p['id']}/confirm", token=tok[name])
        must(st, body, 200)

    st, chain = call("get", "/collectibles/a1/loans")
    show("交割后：所有人是 dan，实物仍在 ben 手里，借展责任不变", st, {
        "owner": chain["owner"], "custodian": chain["custodian"],
        "obligation_count": chain["obligation_count"],
        "next_handoff_to": chain["next_handoff"]["to_holder"],
    })
    assert chain["owner"]["id"] == hid["dan"]
    assert chain["custodian"]["id"] == hid["ben"]
    assert chain["next_handoff"]["to_holder"]["id"] == hid["dan"]

    # the return request addressed to the old owner is dead forever
    st, body = call("post", f"/loans/return-requests/{stale_rr['id']}/accept", token=tok["dan"])
    assert st == 409 and body["error"]["code"] == "RETURN_REQUEST_CLOSED"
    # the old owner can no longer recall; the new owner can
    st, _ = call("post", f"/loans/{root['id']}/recall", token=tok["ann"])
    assert st == 403
    st, _ = call("post", f"/loans/{root['id']}/recall", token=tok["dan"])
    assert st == 200
    rr = call("post", f"/loans/{root['id']}/return-requests", token=tok["ben"])[1]
    st, done = call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["dan"])
    must(st, done, 200)
    assert done["on_loan"] is False and done["custodian"]["id"] == hid["dan"]

    # ---------------------------------------------------------------- #
    # 6. Real concurrent acceptance race: exactly one custodian
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景六：并发接受竞争——只有一人接到实物 ##########")
    offers = []
    for to in ("ben", "cat", "eve"):
        st, o = call(
            "post", "/loans/offers", token=tok["dan"],
            json={"item_id": "a1", "to_holder_id": hid[to], "ttl_seconds": 600},
        )
        must(st, o, 201)
        offers.append((to, o["id"]))

    outcomes = []
    lock = threading.Lock()
    barrier = threading.Barrier(len(offers))

    def race(to, oid):
        barrier.wait()
        s, b = call("post", f"/loans/offers/{oid}/accept", token=tok[to])
        with lock:
            outcomes.append((to, s, b))

    threads = [threading.Thread(target=race, args=(to, oid)) for to, oid in offers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for to, s, b in outcomes:
        print(f"  {to}: HTTP {s}" if s == 200 else
              f"  {to}: HTTP {s} {b.get('error', {}).get('code')}")
    assert sorted(s for _, s, _ in outcomes) == [200, 409, 409]
    chain = call("get", "/collectibles/a1/loans")[1]
    print(f"\n  唯一实际保管人：{chain['custodian']['name']}，责任段数：{chain['obligation_count']}")
    assert chain["obligation_count"] == 1

    print("\n演示完成。")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print("\n演示断言失败：", exc)
        sys.exit(1)
