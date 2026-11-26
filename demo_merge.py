#!/usr/bin/env python3
"""End-to-end demonstration of duplicate-profile merging (合档).

Run the server first (see README), then:

    .venv/bin/python demo_merge.py [BASE_URL]

Scenario: one member registered two accounts (ann + ann2) and their items and
loan history are split between them.  The script proves control of both tokens,
keeps ``ann``, and then shows:

* both tokens required; afterwards the disabled token cannot act;
* items, custody and every outstanding loan segment (with their deadlines)
  now resolve to the kept account; nothing is physically moved;
* open proposals containing the disabled profile are invalidated and their
  items released; offers/return requests from or to it are void, unrelated
  ones survive;
* the old id still resolves to the account that is effective today;
* a same-account segment is closed by the account, recorded as such, and only
  that segment is closed;
* historical borrower/lender snapshots are not rewritten.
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
    print(json.dumps(body, ensure_ascii=False, indent=2)[:2500])


def must(status, body, *ok):
    assert status in ok, (status, body)


def main() -> None:
    call("post", "/clock", json={"mode": "fixed", "now": "2026-11-26T10:00:00Z"})

    def holder(name):
        st, body = call("post", "/holders", json={"name": name})
        must(st, body, 201)
        return body

    ann = holder("ann")          # the profile we keep
    ann2 = holder("ann-2")       # duplicate profile of the same member
    ben = holder("ben")
    cat = holder("cat")
    dan = holder("dan")
    tok = {n: h["token"] for n, h in {"ann": ann, "ann2": ann2, "ben": ben,
                                      "cat": cat, "dan": dan}.items()}
    hid = {n: h["id"] for n, h in {"ann": ann, "ann2": ann2, "ben": ben,
                                   "cat": cat, "dan": dan}.items()}

    # split holdings: the duplicate profile owns al1 and an old loan chain on it
    for owner, item_id, name in [
        ("ann2", "al1", "第二账户的青瓷瓶"),
        ("ann", "a1", "铜镜"),
        ("ann", "a3", "邮票"),
        ("ben", "b1", "木雕"),
        ("cat", "c1", "旧书"),
        ("dan", "d1", "邮票册"),
    ]:
        st, body = call("post", "/collectibles", token=tok[owner],
                        json={"id": item_id, "name": name})
        must(st, body, 201)

    print("\n########## 1. 两个账户的借展链 ##########")
    st, o = call("post", "/loans/offers", token=tok["ann2"],
                 json={"item_id": "al1", "to_holder_id": hid["ben"], "ttl_seconds": 3600})
    must(st, o, 201)
    l1 = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben"])[1]
    st, o = call("post", "/loans/offers", token=tok["ben"],
                 json={"item_id": "al1", "to_holder_id": hid["ann2"], "ttl_seconds": 1800})
    must(st, o, 201)
    l2 = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ann2"])[1]
    st, chain = call("get", "/collectibles/al1/loans")
    show("合档前：al1 属于 ann-2，实物在 ann-2 手里，两段责任", st, {
        "owner": chain["owner"], "custodian": chain["custodian"],
        "obligations": [{"id": x["id"], "lender": x["lender"], "borrower": x["borrower"]}
                        for x in chain["obligations"]],
    })

    print("\n########## 2. 打开提案与待处理请求 ##########")
    # a proposal containing the duplicate profile locks cat's c1
    st, p = call("post", "/proposals", token=tok["ann2"],
                 json={"cycle": [
                     {"holder_id": hid["ann2"], "item_id": "al1"},
                     {"holder_id": hid["cat"], "item_id": "c1"},
                     {"holder_id": hid["dan"], "item_id": "d1"},
                 ], "ttl_seconds": 3600})
    must(st, p, 201)
    call("post", f"/proposals/{p['id']}/confirm", token=tok["cat"])
    # an offer addressed to ann-2 and one issued by it
    st, to_dup = call("post", "/loans/offers", token=tok["ann"],
                      json={"item_id": "a1", "to_holder_id": hid["ann2"], "ttl_seconds": 60})
    must(st, to_dup, 201)
    # an unrelated offer that must survive
    st, unrelated = call("post", "/loans/offers", token=tok["cat"],
                         json={"item_id": "c1", "to_holder_id": hid["dan"], "ttl_seconds": 6000})
    must(st, unrelated, 201)

    print("\n########## 3. 合档：同时证明两个账户的控制权 ##########")
    # missing the second token: cannot prove control of the profile to disable
    st, body = call("post", "/holders/merge", json={
        "keep_holder_id": hid["ann"], "keep_token": tok["ann"],
        "merge_holder_id": hid["ann2"], "merge_token": "not-a-real-token",
    })
    show("伪造/错误令牌（应 403/401）", st, body)
    assert st in {401, 403}

    st, body = call("post", "/holders/merge", json={
        "keep_holder_id": hid["ann"], "keep_token": tok["ann"],
        "merge_holder_id": hid["ann2"], "merge_token": tok["ann2"],
    })
    show("合档成功，保留 ann，停用 ann-2", st, body)
    must(st, body, 200)
    assert body["kept"]["id"] == hid["ann"]

    print("\n########## 4. 停用账户的令牌失效 ##########")
    st, body = call("post", "/collectibles", token=tok["ann2"],
                    json={"id": "nope", "name": "x"})
    show("ann-2 令牌再建藏品（应 403 HOLDER_MERGED）", st, body)
    assert st == 403 and body["error"]["code"] == "HOLDER_MERGED"

    print("\n########## 5. 藏品、保管与责任归到保留账户 ##########")
    st, chain = call("get", "/collectibles/al1/loans")
    show("合档后：al1 属于 ann，实物仍在 ann，两段责任与期限不变", st, {
        "owner": chain["owner"], "custodian": chain["custodian"],
        "obligations": [{"id": x["id"], "lender": x["lender"],
                         "borrower": x["borrower"],
                         "lender_account_id": x["lender_account_id"],
                         "borrower_account_id": x["borrower_account_id"]}
                        for x in chain["obligations"]],
        "next_handoff": chain["next_handoff"],
    })
    assert chain["owner"]["id"] == hid["ann"]
    assert chain["custodian"]["id"] == hid["ann"]
    assert chain["obligation_count"] == 2
    assert chain["obligations"][0]["lender"]["id"] == hid["ann2"]  # history intact
    assert chain["obligations"][0]["lender_account_id"] == hid["ann"]
    assert chain["obligations"][1]["borrower_account_id"] == hid["ann"]

    print("\n########## 6. 未完成提案作废、无关请求存活 ##########")
    st, pv = call("get", f"/proposals/{p['id']}")
    show("包含 ann-2 的提案失效并释放 c1", st, {
        "status": pv["status"], "outcome": pv["outcome"]["code"],
        "c1_available": call("get", "/collectibles/c1")[1]["can_be_confirmed_for_other_proposal"],
    })
    assert pv["status"] == "invalidated" and pv["outcome"]["code"] == "HOLDER_MERGED"
    offers = {o["id"]: o for o in call("get", "/loans/offers")[1]}
    show("发给 ann-2 的邀约作废；无关邀约仍 pending", 200, {
        to_dup["id"]: offers[to_dup["id"]]["status"],
        unrelated["id"]: offers[unrelated["id"]]["status"],
    })
    assert offers[to_dup["id"]]["status"] == "void"
    assert offers[unrelated["id"]]["status"] == "pending"

    print("\n########## 7. 同账户结清：只结一段，不是实物交接 ##########")
    # Close l2 normally first (ben receives it from ann), leaving l1 outstanding.
    st, rr = call("post", f"/loans/{l2['id']}/return-requests", token=tok["ann"])
    show("ann 就最近一段发起还物（接收方是 ben）", st, rr)
    must(st, rr, 201)
    st, done = call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ben"])
    show("ben 接收：l2 以实物交接结清（非同一账户）", st, {
        "return_kind": next(x for x in done["loans"] if x["id"] == l2["id"])["return_kind"],
        "obligation_count": done["obligation_count"],
    })
    must(st, done, 200)
    assert done["obligation_count"] == 1

    # Now create a merge-induced same-account segment.  ann lends a3 to ben,
    # then ben re-lends a3 to ann2's profile... but ann2 is merged.  Instead:
    # ann lends a3 to ben; ben re-lends a3 to cat; merge cat into ann (keep ann)
    # so the latest segment's borrower (cat) and receiver (ben) differ — still
    # not same-account.  The clean way: ben re-lends a3 to ann, and ann and ben
    # are separate.  Use a purpose-built pair: lend a3 ann->ben, ben->(a fresh
    # duplicate profile of ben), then merge that duplicate into ben.
    ben2 = holder("ben-2")
    tok["ben2"], hid["ben2"] = ben2["token"], ben2["id"]
    st, o = call("post", "/loans/offers", token=tok["ann"],
                 json={"item_id": "a3", "to_holder_id": hid["ben"], "ttl_seconds": 3600})
    must(st, o, 201)
    a3_l1 = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben"])[1]
    st, o = call("post", "/loans/offers", token=tok["ben"],
                 json={"item_id": "a3", "to_holder_id": hid["ben2"], "ttl_seconds": 1800})
    must(st, o, 201)
    a3_l2 = call("post", f"/loans/offers/{o['id']}/accept", token=tok["ben2"])[1]

    st, body = call("post", "/holders/merge", json={
        "keep_holder_id": hid["ben"], "keep_token": tok["ben"],
        "merge_holder_id": hid["ben2"], "merge_token": tok["ben2"],
    })
    must(st, body, 200)

    st, chain = call("get", "/collectibles/a3/loans")
    latest = chain["obligations"][-1]
    show("ben-2 并入 ben：最新一段还物双方同属 ben", st, {
        "latest": latest["id"],
        "same_account_after_merge": latest["same_account_after_merge"],
        "return_receiver": latest["return_receiver"],
    })
    assert latest["id"] == a3_l2["id"]
    assert latest["same_account_after_merge"] is True

    st, rr = call("post", f"/loans/{a3_l2['id']}/return-requests", token=tok["ben"])
    must(st, rr, 201)
    st, done = call("post", f"/loans/return-requests/{rr['id']}/accept", token=tok["ben"])
    must(st, done, 200)
    l2_view = next(x for x in done["loans"] if x["id"] == a3_l2["id"])
    show("ben 本人结清该段：记录为合档后同账户结清，只结这一段", st, {
        "return_kind": l2_view["return_kind"],
        "remaining_obligations": done["obligation_count"],
        "remaining_ids": [x["id"] for x in done["obligations"]],
    })
    assert l2_view["return_kind"] == "SAME_ACCOUNT_AFTER_MERGE"
    assert done["obligation_count"] == 1
    assert done["obligations"][0]["id"] == a3_l1["id"]

    print("\n########## 8. 旧编号解析到最终有效账户 ##########")
    st, view = call("get", f"/holders/{hid['ann2']}")
    show("查询被停用编号", st, {
        "status": view["status"], "merged_into": view["merged_into"],
        "current_account_id": view["current_account_id"],
    })
    assert view["current_account_id"] == hid["ann"]

    print("\n########## 9. 保留账户可再合并，旧编号仍指向最终账户 ##########")
    st, body = call("post", "/holders/merge", json={
        "keep_holder_id": hid["cat"], "keep_token": tok["cat"],
        "merge_holder_id": hid["ann"], "merge_token": tok["ann"],
    })
    must(st, body, 200)
    for old in (hid["ann2"], hid["ann"]):
        st, view = call("get", f"/holders/{old}")
        show(f"{old} 解析到最终账户", st, view)
        assert view["current_account_id"] == hid["cat"]

    print("\n演示完成。")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print("\n演示断言失败：", exc)
        sys.exit(1)
