#!/usr/bin/env python3
"""End-to-end demonstration of the swap service.

Run the server first (see README), then:

    .venv/bin/python demo.py [BASE_URL]

The script drives a *real* HTTP server, uses the local clock API to pin time,
and shows two intersecting cycles with a shared item plus a cross-proposal
release.  It prints JSON responses and a compact final summary.
"""

from __future__ import annotations

import json
import sys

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
    print(json.dumps(body, ensure_ascii=False, indent=2)[:4000])


def main() -> None:
    # Pin the clock so deadline behaviour is deterministic.
    st, body = call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:00:00Z"})
    show("固定时钟", st, body)

    holders = {}
    for name in ("ann", "ben", "cat", "dan", "eve"):
        st, body = call("post", "/holders", json={"name": name})
        assert st == 201, body
        holders[name] = body

    items = {
        "ann": ("a1", "青瓷瓶"),
        "ben": ("b1", "木雕"),
        "cat": ("c1", "旧书"),
        "dan": ("d1", "邮票册"),
        "eve": ("e1", "银饰"),
    }
    for owner, (item_id, item_name) in items.items():
        st, body = call(
            "post",
            "/collectibles",
            token=holders[owner]["token"],
            json={"id": item_id, "name": item_name},
        )
        assert st == 201, body
    print("\n收藏品：", {v[0]: k for k, v in items.items()})

    hid = {name: h["id"] for name, h in holders.items()}

    # P1: ann(a1) -> ben(b1) -> cat(c1); receive order: ann gets b1, ben gets c1, cat gets a1
    st, p1 = call(
        "post",
        "/proposals",
        token=holders["ann"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["ann"], "item_id": "a1"},
                {"holder_id": hid["ben"], "item_id": "b1"},
                {"holder_id": hid["cat"], "item_id": "c1"},
            ],
            "expires_at": "2026-11-26T10:20:00Z",
        },
    )
    show("P1 提案（ann→ben→cat）", st, p1)
    assert st == 201, p1
    P1 = p1["id"]

    # P2: ann(a1) -> cat(c1) -> dan(d1); shares a1 and c1 with P1
    st, p2 = call(
        "post",
        "/proposals",
        token=holders["ann"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["ann"], "item_id": "a1"},
                {"holder_id": hid["cat"], "item_id": "c1"},
                {"holder_id": hid["dan"], "item_id": "d1"},
            ],
            "expires_at": "2026-11-26T10:20:00Z",
        },
    )
    show("P2 提案（ann→cat→dan，与 P1 相交）", st, p2)
    assert st == 201, p2
    P2 = p2["id"]

    # ann confirms P1 first: a1 is now locked to P1.
    st, body = call("post", f"/proposals/{P1}/confirm", token=holders["ann"]["token"])
    show("ann 确认 P1", st, body)
    st, body = call("post", f"/proposals/{P2}/confirm", token=holders["ann"]["token"])
    show("ann 想再把 a1 确认给 P2（应被拒绝）", st, body)
    assert st == 409

    st, body = call("get", "/collectibles/a1")
    show("a1 视图：仍在 ann 名下但显示暂不可另行确认", st, body)

    # P2 gets c1 and d1 confirmed by cat and dan.
    for name in ("cat", "dan"):
        st, body = call("post", f"/proposals/{P2}/confirm", token=holders[name]["token"])
        show(f"{name} 确认 P2", st, body)
        assert st == 200, body

    # Now P1 cannot take c1: it is reserved by P2.
    st, body = call("post", f"/proposals/{P1}/confirm", token=holders["cat"]["token"])
    show("cat 想把 c1 确认给 P1（应被 P2 锁定拒绝）", st, body)
    assert st == 409

    # dan rejects P2: all its confirmations release at once.
    st, body = call("post", f"/proposals/{P2}/reject", token=holders["dan"]["token"])
    show("dan 拒绝 P2：整案结束并解除全部确认", st, body)
    assert st == 200

    st, body = call("get", "/collectibles/d1")
    show("d1 立即可用于其他方案", st, body)
    assert body["can_be_confirmed_for_other_proposal"] is True

    # Now P1 can be completed by cat, and ann+ben had already confirmed.
    for name in ("ben", "cat"):
        st, body = call("post", f"/proposals/{P1}/confirm", token=holders[name]["token"])
        show(f"{name} 确认 P1", st, body)
        assert st == 200, body

    st, body = call("get", f"/proposals/{P1}")
    show("P1 最终结果", st, body)
    assert body["status"] == "settled"

    # ---------------------------------------------------------------- #
    # Second scenario: settlement invalidates an intersecting proposal
    # and releases its still-active confirmations across proposals.
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景二：交割导致相交提案失效并跨方案释放 ##########")

    # Reset clock forward a little; create z1 for eve.
    st, body = call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T11:00:00Z"})
    st, z1 = call(
        "post", "/collectibles", token=holders["eve"]["token"], json={"id": "z1", "name": "怀表"}
    )
    show("eve 新收藏品 z1", st, z1)

    # P3: ann(a2) -> ben(b1) -> cat(c1)  -- note b1/c1 are back to ben/cat? No:
    # after P1 settled ann holds b1, ben holds c1, cat holds a1.  So use current
    # holdings: P3: ben(c1) -> cat(a1) -> ann(b1)
    st, p3 = call(
        "post",
        "/proposals",
        token=holders["ben"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["ben"], "item_id": "c1"},
                {"holder_id": hid["cat"], "item_id": "a1"},
                {"holder_id": hid["ann"], "item_id": "b1"},
            ],
            "expires_at": "2026-11-26T11:30:00Z",
        },
    )
    show("P3 提案（使用 P1 交割后的当前持有）", st, p3)
    assert st == 201, p3
    P3 = p3["id"]

    # P4 lists ben's c1 (but ben will NOT confirm it, so no reservation) and
    # two items that ARE confirmed: dan's d1 and eve's e1.
    st, p4 = call(
        "post",
        "/proposals",
        token=holders["eve"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["ben"], "item_id": "c1"},
                {"holder_id": hid["dan"], "item_id": "d1"},
                {"holder_id": hid["eve"], "item_id": "e1"},
            ],
            "expires_at": "2026-11-26T11:30:00Z",
        },
    )
    show("P4 提案（列出 ben 的 c1，但由 dan/eve 先确认其他物品）", st, p4)
    assert st == 201, p4
    P4 = p4["id"]

    for name in ("dan", "eve"):
        st, body = call("post", f"/proposals/{P4}/confirm", token=holders[name]["token"])
        show(f"{name} 确认 P4（物品被锁定）", st, body)
        assert st == 200, body

    st, body = call("get", "/collectibles/d1")
    assert body["can_be_confirmed_for_other_proposal"] is False

    # P3 settles: ben/cat/ann all confirm.  After settlement ben no longer holds
    # c1, so P4's listed holder for c1 is stale -> P4 must be invalidated and its
    # confirmations on d1/e1 released immediately.
    for name in ("ben", "cat", "ann"):
        st, body = call("post", f"/proposals/{P3}/confirm", token=holders[name]["token"])
        show(f"{name} 确认 P3", st, body)
        assert st == 200, body
    st, body = call("get", f"/proposals/{P3}")
    show("P3 交割完成", st, body)
    assert body["status"] == "settled"

    st, body = call("get", f"/proposals/{P4}")
    show("P4 因交割而失效，确认已释放", st, body)
    assert body["status"] == "invalidated"
    assert body["outcome"]["invalidated_by"] == P3

    st, body = call("get", "/collectibles/d1")
    show("d1 跨方案释放，立即可用", st, body)
    assert body["can_be_confirmed_for_other_proposal"] is True

    # And d1 can be confirmed elsewhere at once.
    st, p5 = call(
        "post",
        "/proposals",
        token=holders["dan"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["dan"], "item_id": "d1"},
                {"holder_id": hid["eve"], "item_id": "e1"},
                {"holder_id": hid["cat"], "item_id": "b1"},
            ],
            "expires_at": "2026-11-26T12:00:00Z",
        },
    )
    show("P5 立即复用 d1", st, p5)
    assert st == 201, p5
    st, body = call("post", f"/proposals/{p5['id']}/confirm", token=holders["dan"]["token"])
    show("dan 确认 P5", st, body)
    assert st == 200

    # ---------------------------------------------------------------- #
    # Third scenario: genuinely concurrent requests racing for one item.
    # ---------------------------------------------------------------- #
    print("\n\n########## 场景三：并发确认竞争同一件藏品 ##########")

    # Move the clock and build two fresh cycles that both use cat's b1 and
    # ann's c1 (current holdings after the earlier settlements).
    st, _ = call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T12:00:00Z"})
    st, r1 = call(
        "post",
        "/proposals",
        token=holders["cat"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["cat"], "item_id": "b1"},
                {"holder_id": hid["dan"], "item_id": "d1"},
                {"holder_id": hid["ann"], "item_id": "c1"},
            ],
            "expires_at": "2026-11-26T13:00:00Z",
        },
    )
    st, r2 = call(
        "post",
        "/proposals",
        token=holders["cat"]["token"],
        json={
            "cycle": [
                {"holder_id": hid["cat"], "item_id": "b1"},
                {"holder_id": hid["ann"], "item_id": "c1"},
                {"holder_id": hid["eve"], "item_id": "e1"},
            ],
            "expires_at": "2026-11-26T13:00:00Z",
        },
    )
    assert st == 201, r2
    R1, R2 = r1["id"], r2["id"]
    show("R1（cat→dan→ann）与 R2（cat→ann→eve）都列出 cat 的 b1", 201, {
        "R1": R1, "R2": R2,
    })

    import threading

    outcomes: list = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def race(pid):
        barrier.wait()
        s, b = call("post", f"/proposals/{pid}/confirm", token=holders["cat"]["token"])
        with lock:
            outcomes.append((pid, s, b))

    threads = [threading.Thread(target=race, args=(R1,)), threading.Thread(target=race, args=(R2,))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for pid, s, b in outcomes:
        label = "R1" if pid == R1 else "R2"
        if s == 200:
            print(f"\n  {label} 胜出：确认成功")
        else:
            err = b.get("error", {})
            print(
                f"\n  {label} 落败：HTTP {s} {err.get('code')} — "
                f"b1 已被提案 {err.get('reserved_by_proposal')} 锁定"
            )

    st, item = call("get", "/collectibles/b1")
    show("并发之后：b1 只被一个提案锁定，归属仍是 cat", st, {
        "holder": item["holder"],
        "pending_confirmation": item["pending_confirmation"],
        "can_be_confirmed_for_other_proposal": item["can_be_confirmed_for_other_proposal"],
    })
    # exactly one winner, and b1 is locked to it
    winners = [pid for pid, s, _ in outcomes if s == 200]
    losers = [pid for pid, s, _ in outcomes if s != 200]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    assert item["pending_confirmation"]["proposal_id"] == winners[0]
    loser_body = next(b for pid, s, b in outcomes if s != 200)
    assert loser_body["error"]["code"] == "ITEM_RESERVED"
    assert loser_body["error"]["reserved_by_proposal"] == winners[0]

    print("\n\n########## 最终持有关系 ##########")
    st, body = call("get", "/collectibles")
    for item in body:
        print(f"  {item['id']:>3} {item['name']:<6} -> {item['holder']['name']}")
    print("\n演示完成。")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print("\n演示断言失败：", exc)
        sys.exit(1)
