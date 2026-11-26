#!/usr/bin/env python3
"""End-to-end demonstration of guarantee points (担保积分).

Run the server first (see README), then:

    .venv/bin/python demo_points.py [BASE_URL]

The script drives a *real* HTTP server, pins the clock through the clock API,
and walks through the whole feature:

  1. a trustee is bootstrapped with a token independent of member tokens;
  2. points are granted with idempotent references (replay / conflict);
  3. a loan offer negotiates a guarantee, acceptance freezes the borrower's
     points (insufficient balance blocks the handoff but keeps the offer);
  4. after a physical return the receiver has a 48-hour claim window;
  5. one claim is approved (partial), another segment lapses unclaimed and the
     deterministic sweep releases its escrow -- even across simulated downtime;
  6. a same-account settlement after a profile merge refunds immediately
     without entering any claim window.

Points are internal group scrip only: there is no payment endpoint anywhere.
"""

from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, holder_token: str | None = None,
         trustee_token: str | None = None, **kwargs):
    headers = {}
    if holder_token:
        headers["X-Holder-Token"] = holder_token
    if trustee_token:
        headers["X-Trustee-Token"] = trustee_token
    r = httpx.request(method, BASE + path, headers=headers, timeout=10, **kwargs)
    try:
        body = r.json()
    except ValueError:
        body = r.text
    return r.status_code, body


def show(label: str, status: int, body) -> None:
    print(f"\n=== {label} (HTTP {status}) ===")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:2500])


def must(status, body, *ok):
    assert status in ok, (status, body)


def main() -> None:
    st, body = call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:00:00Z"})
    show("固定时钟", st, body)

    holders = {}
    for name in ("ann", "ben", "cat", "dan"):
        st, body = call("post", "/holders", json={"name": name})
        assert st == 201, body
        holders[name] = body
    tok = {n: h["token"] for n, h in holders.items()}
    hid = {n: h["id"] for n, h in holders.items()}

    st, body = call(
        "post", "/collectibles", holder_token=tok["ann"],
        json={"id": "a1", "name": "青瓷瓶"},
    )
    must(st, body, 201)

    # ---------------------------------------------------------------- #
    # 1. Trustee identity (separate credentials) and idempotent grants
    # ---------------------------------------------------------------- #
    print("\n\n########## 1. 理事与积分发放 ##########")
    st, trustee = call("post", "/trustees", json={"name": "理事甲"})
    must(st, trustee, 201)
    ttoken = trustee["token"]
    print("首任理事免令牌引导：", trustee["id"], "bootstrap =", trustee["bootstrap"])

    st, body = call("post", "/trustees", json={"name": "理事乙"})
    print("无理事令牌再建立理事 ->", st, body["error"]["code"])
    st, second = call("post", "/trustees", trustee_token=ttoken, json={"name": "理事乙"})
    must(st, second, 201)

    st, g1 = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["ben"], "amount": 100, "reference": "GR-2026-001"},
    )
    must(st, g1, 201)
    show("向 ben 发放 100 积分（编号 GR-2026-001）", st, g1)

    st, replay = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["ben"], "amount": 100, "reference": "GR-2026-001"},
    )
    print("同一编号原样重放 ->", st, "idempotent_replay =", replay["idempotent_replay"])

    st, conflict = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["ben"], "amount": 50, "reference": "GR-2026-001"},
    )
    print("同编号改金额 ->", st, conflict["error"]["code"])

    st, conflict = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["cat"], "amount": 100, "reference": "GR-2026-001"},
    )
    print("同编号改收款人 ->", st, conflict["error"]["code"])

    st, points = call("get", "/points/me", holder_token=tok["ben"])
    show("ben 查询自己的可用/冻结积分", st, points)

    # ---------------------------------------------------------------- #
    # 2. Guarantee on an offer; freezing on acceptance
    # ---------------------------------------------------------------- #
    print("\n\n########## 2. 邀约约定担保，接收时冻结 ##########")
    st, offer = call(
        "post", "/loans/offers", holder_token=tok["ann"],
        json={
            "item_id": "a1", "to_holder_id": hid["ben"],
            "ttl_seconds": 7200, "guarantee_amount": 120,
        },
    )
    must(st, offer, 201)
    st, blocked = call(
        "post", f"/loans/offers/{offer['id']}/accept", holder_token=tok["ben"]
    )
    show("可用积分不足：交接被拒，邀约保持有效", st, blocked)
    assert blocked["error"]["code"] == "INSUFFICIENT_POINTS"

    st, _ = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["ben"], "amount": 20, "reference": "GR-2026-002"},
    )
    must(st, _, 201)
    st, loan = call(
        "post", f"/loans/offers/{offer['id']}/accept", holder_token=tok["ben"]
    )
    must(st, loan, 200)
    show("积分充足后接收成功，担保被冻结", st, loan)
    st, points = call("get", "/points/me", holder_token=tok["ben"])
    print("ben 当前积分：可用", points["available_points"], "冻结", points["frozen_points"])

    st, gv = call(
        "get", f"/loans/{loan['id']}/guarantee", holder_token=tok["cat"]
    )
    print("无关会员 cat 查看担保 ->", st, gv["error"]["code"])
    st, gv = call(
        "get", f"/loans/{loan['id']}/guarantee", trustee_token=ttoken
    )
    show("理事查看该段担保状态", st, gv)

    # ---------------------------------------------------------------- #
    # 3. Return, 48h claim window, trustee decision
    # ---------------------------------------------------------------- #
    print("\n\n########## 3. 还物、48 小时索赔期与理事结案 ##########")
    st, rr = call(
        "post", f"/loans/{loan['id']}/return-requests", holder_token=tok["ben"]
    )
    must(st, rr, 201)
    st, _ = call(
        "post", f"/loans/return-requests/{rr['id']}/accept", holder_token=tok["ann"]
    )
    must(st, _, 200)
    st, gv = call(
        "get", f"/loans/{loan['id']}/guarantee", holder_token=tok["ann"]
    )
    show("实物还物成功，索赔窗口开启（48 小时）", st, gv)

    st, claim = call(
        "post", f"/loans/{loan['id']}/claims", holder_token=tok["ann"],
        json={"amount": 80, "description": "瓶口出现裂纹，影响陈列"},
    )
    must(st, claim, 201)
    show("实际接收人 ann 报案 80 积分", st, claim)

    st, decision = call(
        "post", f"/claims/{claim['id']}/decision", trustee_token=ttoken,
        json={"decision": "approved", "approved_amount": 60, "note": "核定部分损坏"},
    )
    must(st, decision, 200)
    show("理事核准 60：ann 得 60，其余 60 退还 ben", st, decision)
    st, ann_pts = call(
        "get", f"/holders/{hid['ann']}/points", trustee_token=ttoken
    )
    st, ben_pts = call("get", "/points/me", holder_token=tok["ben"])
    print("ann 可用积分：", ann_pts["available_points"])
    print("ben 可用积分：", ben_pts["available_points"], "冻结：", ben_pts["frozen_points"])

    # ---------------------------------------------------------------- #
    # 4. Unclaimed segment: the sweep releases after the window
    # ---------------------------------------------------------------- #
    print("\n\n########## 4. 未报案担保在截止后自动退回（含模拟停机） ##########")
    st, offer2 = call(
        "post", "/loans/offers", holder_token=tok["ann"],
        json={
            "item_id": "a1", "to_holder_id": hid["cat"],
            "ttl_seconds": 7200, "guarantee_amount": 15,
        },
    )
    must(st, offer2, 201)
    st, _ = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["cat"], "amount": 15, "reference": "GR-2026-003"},
    )
    must(st, _, 201)
    st, loan2 = call(
        "post", f"/loans/offers/{offer2['id']}/accept", holder_token=tok["cat"]
    )
    must(st, loan2, 200)
    st, rr2 = call(
        "post", f"/loans/{loan2['id']}/return-requests", holder_token=tok["cat"]
    )
    must(st, rr2, 201)
    st, _ = call(
        "post", f"/loans/return-requests/{rr2['id']}/accept", holder_token=tok["ann"]
    )
    must(st, _, 200)
    print("第二段已还物，cat 的 15 积分仍冻结，等待 48 小时")

    # simulate the service being down across the deadline, then a plain read.
    # advance-only keeps the pinned clock and moves it forward by the offset.
    call(
        "post", "/clock",
        json={"mode": "fixed", "advance_seconds": 48 * 3600 + 5},
    )
    st, cat_pts = call("get", "/points/me", holder_token=tok["cat"])
    show("跨过截止时间后的第一次查询：未报案担保已全额退回", st, cat_pts)
    assert cat_pts["frozen_points"] == 0 and cat_pts["available_points"] == 15
    st, late = call(
        "post", f"/loans/{loan2['id']}/claims", holder_token=tok["ann"],
        json={"amount": 5, "description": "迟报"},
    )
    print("截止后报案 ->", st, late["error"]["code"])

    # ---------------------------------------------------------------- #
    # 5. Same-account settlement after a merge: instant refund, no window
    # ---------------------------------------------------------------- #
    print("\n\n########## 5. 合档后同账户结清：当场全额退回，无索赔期 ##########")
    st, alice = call("post", "/holders", json={"name": "alice（dan 的重复档案）"})
    must(st, alice, 201)
    st, _ = call(
        "post", "/collectibles", holder_token=alice["token"],
        json={"id": "al1", "name": "第二账户藏品"},
    )
    must(st, _, 201)
    st, _ = call(
        "post", "/points/grants", trustee_token=ttoken,
        json={"holder_id": hid["dan"], "amount": 30, "reference": "GR-2026-004"},
    )
    must(st, _, 201)
    st, offer3 = call(
        "post", "/loans/offers", holder_token=alice["token"],
        json={
            "item_id": "al1", "to_holder_id": hid["dan"],
            "ttl_seconds": 3600, "guarantee_amount": 30,
        },
    )
    must(st, offer3, 201)
    st, loan3 = call(
        "post", f"/loans/offers/{offer3['id']}/accept", holder_token=tok["dan"]
    )
    must(st, loan3, 200)
    st, merged = call(
        "post", "/holders/merge",
        json={
            "keep_holder_id": hid["dan"], "keep_token": tok["dan"],
            "merge_holder_id": alice["id"], "merge_token": alice["token"],
        },
    )
    must(st, merged, 200)
    st, rr3 = call(
        "post", f"/loans/{loan3['id']}/return-requests", holder_token=tok["dan"]
    )
    must(st, rr3, 201)
    st, done = call(
        "post", f"/loans/return-requests/{rr3['id']}/accept", holder_token=tok["dan"]
    )
    must(st, done, 200)
    kind = done["return_requests"][0]["completion_kind"]
    print("同账户结清方式：", kind)
    st, dan_pts = call("get", "/points/me", holder_token=tok["dan"])
    show("担保当场全额退回，不进入索赔期", st, dan_pts)
    assert dan_pts["frozen_points"] == 0

    st, health = call("get", "/health")
    show("健康检查中的积分与担保计数", st, health)
    print("\n演示完成。")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:  # pragma: no cover - demo diagnostics
        print("\n演示断言失败：", exc)
        sys.exit(1)
