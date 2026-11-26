"""Domain logic for the cashless collectible-swap service.

Rules implemented here (see README for the full rationale):

1. A proposal is an explicit cycle of at least three distinct holders.  Each
   participant gives exactly one item they currently hold and receives the
   item given away by the previous participant in the cycle.
2. The same item may appear in several open proposals.  However, the moment
   one holder confirms, that item is reservation-locked to that proposal and
   cannot be confirmed into another one.
3. A confirmation is only valid while every item in the proposal is still
   held by the holder recorded for it.  Confirmations must be made by the
   token owner; nobody can confirm on somebody else's behalf.
4. When all participants have confirmed, ownership changes are applied in one
   transaction, all-or-nothing.
5. A settlement that invalidates another open proposal (because one of its
   listed holders no longer holds the listed item) invalidates that proposal
   **immediately** and releases every confirmation it held, so its other
   items become available for other proposals right away.
6. Before settlement any participant may reject the proposal or withdraw
   their own confirmation; either action closes the whole proposal and
   releases all of its confirmations.  A settled proposal can never be
   reverted.
7. A proposal expires at its explicit deadline.  Any read or write that
   observes an overdue proposal finalises the expiry before answering and
   never treats its confirmations as live again.

Concurrency: each operation runs in a ``BEGIN IMMEDIATE`` SQLite transaction
(``service.serialized_tx``), which gives one global linearization point for
competing confirmations, settlements, rejections and deadline expiries.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import uuid

from .clock import Clock, iso, parse_epoch
from .db import serialized_tx

OPEN = "open"
SETTLED = "settled"
REJECTED = "rejected"
EXPIRED = "expired"
INVALIDATED = "invalidated"
CLOSED_STATES = {SETTLED, REJECTED, EXPIRED, INVALIDATED}

# Loan offer / return-request lifecycle states.
OFFER_PENDING = "pending"
OFFER_ACCEPTED = "accepted"
OFFER_EXPIRED = "expired"
OFFER_VOID = "void"
RETURN_PENDING = "pending"
RETURN_COMPLETED = "completed"
RETURN_VOID = "void"

# Machine-readable reasons an offer / return request stops being usable.
REASON_SUPERSEDED_HANDOFF = "SUPERSEDED_BY_HANDOFF"
REASON_SUPERSEDED_RETURN = "SUPERSEDED_BY_RETURN"
REASON_CHAIN_FROZEN = "CHAIN_FROZEN"
REASON_RECALLED = "LOAN_RECALLED"
REASON_OWNERSHIP_CHANGED = "OWNERSHIP_CHANGED"
REASON_BORROWER_IN_CHAIN = "BORROWER_ALREADY_IN_CHAIN"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class ApiError(Exception):
    """An expected, client-visible failure with a machine-readable code."""

    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def payload(self) -> dict:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                **self.extra,
            }
        }


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class SwapService:
    def __init__(self, db_path: str, clock: Clock):
        self.db_path = db_path
        self.clock = clock

    # -- internal helpers --------------------------------------------------- #

    def _now(self) -> float:
        return self.clock.now()

    def _holder_by_token(self, conn: sqlite3.Connection, token: str | None) -> sqlite3.Row:
        if not token:
            raise ApiError(401, "MISSING_TOKEN", "缺少 X-Holder-Token 请求头")
        row = conn.execute("SELECT * FROM holders WHERE token = ?", (token,)).fetchone()
        if row is None:
            raise ApiError(401, "INVALID_TOKEN", "持有人令牌无效")
        return row

    def _holder_by_id(self, conn: sqlite3.Connection, holder_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM holders WHERE id = ?", (holder_id,)).fetchone()

    def _collectible(self, conn: sqlite3.Connection, item_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM collectibles WHERE id = ?", (item_id,)).fetchone()

    def _proposal(self, conn: sqlite3.Connection, proposal_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()

    def _participants(self, conn: sqlite3.Connection, proposal_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM participants WHERE proposal_id = ? ORDER BY position",
            (proposal_id,),
        ).fetchall()

    def _log(
        self,
        conn: sqlite3.Connection,
        now: float,
        kind: str,
        proposal_id: str | None = None,
        actor: str | None = None,
        **data,
    ) -> None:
        conn.execute(
            "INSERT INTO events (at, proposal_id, kind, actor, data) VALUES (?, ?, ?, ?, ?)",
            (now, proposal_id, kind, actor, json.dumps(data, ensure_ascii=False, sort_keys=True)),
        )

    # -- proposal lifecycle helpers ---------------------------------------- #

    def _release_all_confirmations(
        self, conn: sqlite3.Connection, proposal_id: str, now: float, reason: str
    ) -> list[dict]:
        """Drop every reservation of a proposal and mark confirmations released."""
        released = conn.execute(
            "SELECT * FROM confirmations WHERE proposal_id = ? AND released_at IS NULL",
            (proposal_id,),
        ).fetchall()
        conn.execute("DELETE FROM reservations WHERE proposal_id = ?", (proposal_id,))
        conn.execute(
            "UPDATE confirmations SET released_at = ?, release_reason = ? "
            "WHERE proposal_id = ? AND released_at IS NULL",
            (now, reason, proposal_id),
        )
        for row in released:
            self._log(
                conn,
                now,
                "CONFIRMATION_RELEASED",
                proposal_id=proposal_id,
                actor=row["holder_id"],
                item=row["item_id"],
                reason=reason,
            )
        return [dict(r) for r in released]

    def _close(
        self,
        conn: sqlite3.Connection,
        proposal: sqlite3.Row,
        status: str,
        code: str,
        message: str,
        now: float,
        actor: str | None = None,
        invalidated_by: str | None = None,
    ) -> None:
        conn.execute(
            "UPDATE proposals SET status = ?, closed_at = ?, reason_code = ?, reason = ?, "
            "closed_by = ?, invalidated_by = ? WHERE id = ?",
            (status, now, code, message, actor, invalidated_by, proposal["id"]),
        )
        self._log(
            conn,
            now,
            status.upper(),
            proposal_id=proposal["id"],
            actor=actor,
            code=code,
            message=message,
            invalidated_by=invalidated_by,
        )

    def _expire_if_due(
        self, conn: sqlite3.Connection, proposal: sqlite3.Row, now: float
    ) -> sqlite3.Row:
        if proposal["status"] == OPEN and now >= proposal["expires_at"]:
            conn.execute(
                "UPDATE proposals SET status = 'expired', closed_at = ?, "
                "reason_code = 'DEADLINE_REACHED', "
                "reason = ?, invalidated_by = NULL WHERE id = ?",
                (
                    now,
                    f"截止时间 {iso(proposal['expires_at'])} 已到，提案自动失效",
                    proposal["id"],
                ),
            )
            self._release_all_confirmations(conn, proposal["id"], now, "PROPOSAL_EXPIRED")
            self._log(
                conn,
                now,
                "EXPIRED",
                proposal_id=proposal["id"],
                code="DEADLINE_REACHED",
                deadline=iso(proposal["expires_at"]),
            )
            proposal = self._proposal(conn, proposal["id"])
        return proposal

    def _scan_invalidations(self, conn: sqlite3.Connection, now: float) -> list[str]:
        """Invalidate every open proposal whose holders no longer match reality."""
        open_ids = conn.execute(
            "SELECT id FROM proposals WHERE status = 'open' ORDER BY created_at"
        ).fetchall()
        invalidated: list[str] = []
        for pid_row in open_ids:
            pid = pid_row["id"]
            parts = self._participants(conn, pid)
            mismatches = []
            for part in parts:
                item = self._collectible(conn, part["item_id"])
                if item is None or item["holder_id"] != part["holder_id"]:
                    cause = None
                    transfer = conn.execute(
                        "SELECT * FROM transfers WHERE item_id = ? AND from_holder = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (part["item_id"], part["holder_id"]),
                    ).fetchone()
                    if transfer is not None:
                        cause = transfer["proposal_id"]
                    mismatches.append(
                        {
                            "holder_id": part["holder_id"],
                            "item_id": part["item_id"],
                            "expected_holder": part["holder_id"],
                            "actual_holder": None if item is None else item["holder_id"],
                            "caused_by_proposal": cause,
                        }
                    )
            if not mismatches:
                continue
            proposal = self._proposal(conn, pid)
            cause_pid = next(
                (m["caused_by_proposal"] for m in mismatches if m["caused_by_proposal"]), None
            )
            first = mismatches[0]
            item_name = None
            item_row = self._collectible(conn, first["item_id"])
            if item_row is not None:
                item_name = item_row["name"]
            message = (
                f"原持有人已不再持有物品 {first['item_id']}"
                f"（{item_name}）：列出持有人 {first['expected_holder']}，"
                f"现持有人 {first['actual_holder']}"
            )
            if cause_pid:
                message += f"，由提案 {cause_pid} 的交割导致"
            self._close(
                conn,
                proposal,
                INVALIDATED,
                "HOLDER_MISMATCH",
                message,
                now,
                invalidated_by=cause_pid,
            )
            self._release_all_confirmations(conn, pid, now, "PROPOSAL_INVALIDATED")
            self._log(
                conn,
                now,
                "INVALIDATED",
                proposal_id=pid,
                code="HOLDER_MISMATCH",
                mismatches=mismatches,
                invalidated_by=cause_pid,
            )
            invalidated.append(pid)
        return invalidated

    def _sweep(self, conn: sqlite3.Connection, now: float) -> dict:
        """Finalise overdue proposals, holder-mismatch invalidations and loans.

        Runs at the beginning of every request transaction.  A request that
        observes a deadline or an invalidated cycle therefore never acts on
        stale confirmations; the same transaction also finalises expired loan
        offers and freezes loan subtrees whose segment was recalled or overdue.
        """
        expired = []
        for row in conn.execute(
            "SELECT * FROM proposals WHERE status = 'open' AND expires_at <= ? "
            "ORDER BY created_at, id",
            (now,),
        ).fetchall():
            updated = self._expire_if_due(conn, row, now)
            expired.append(updated["id"])
        invalidated = self._scan_invalidations(conn, now)
        loans_swept = self._sweep_loans(conn, now)
        return {
            "expired": expired,
            "invalidated": invalidated,
            **loans_swept,
        }

    # -- serialisation / presentation -------------------------------------- #

    def _item_view(self, conn: sqlite3.Connection, item: sqlite3.Row, now: float) -> dict:
        holder = self._holder_by_id(conn, item["holder_id"])
        reservation = conn.execute(
            "SELECT * FROM reservations WHERE item_id = ?", (item["id"],)
        ).fetchone()
        pending = None
        if reservation is not None:
            prop = self._proposal(conn, reservation["proposal_id"])
            pending = {
                "proposal_id": reservation["proposal_id"],
                "proposal_status": prop["status"] if prop else None,
                "confirmed_by_holder": reservation["holder_id"],
                "reserved_at": iso(reservation["reserved_at"]),
            }
        last_transfer = conn.execute(
            "SELECT * FROM transfers WHERE item_id = ? ORDER BY id DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
        transfer_view = None
        if last_transfer is not None:
            prop = self._proposal(conn, last_transfer["proposal_id"])
            transfer_view = {
                "proposal_id": last_transfer["proposal_id"],
                "from_holder": last_transfer["from_holder"],
                "to_holder": last_transfer["to_holder"],
                "at": iso(last_transfer["at"]),
                "reason": {
                    "status": prop["status"] if prop else None,
                    "code": prop["reason_code"] if prop else None,
                    "message": prop["reason"] if prop else None,
                },
            }

        # Touring-loan summary.  ``holder`` stays the *owner*; custodian tells
        # who physically holds the item while it is on loan.
        active_loans = self._active_loans(conn, item["id"])
        latest_loan = active_loans[-1] if active_loans else None
        custodian_id = (
            latest_loan["borrower_id"] if latest_loan is not None else item["holder_id"]
        )
        custodian = self._holder_by_id(conn, custodian_id)
        loan_summary = None
        if active_loans:
            loan_summary = {
                "on_loan": True,
                "custodian": {
                    "id": custodian_id,
                    "name": custodian["name"] if custodian else None,
                },
                "root_loan_id": active_loans[0]["id"],
                "latest_loan_id": latest_loan["id"],
                "segment_count": len(active_loans),
                "frozen": self._chain_is_frozen(conn, active_loans, now),
                "latest_due_at": iso(latest_loan["due_at"]),
                "latest_overdue": now >= latest_loan["due_at"],
            }
        return {
            "id": item["id"],
            "name": item["name"],
            "holder": {"id": item["holder_id"], "name": holder["name"] if holder else None},
            "owner": {"id": item["holder_id"], "name": holder["name"] if holder else None},
            "custodian": {
                "id": custodian_id,
                "name": custodian["name"] if custodian else None,
            },
            "on_loan": bool(active_loans),
            "loan": loan_summary,
            "pending_confirmation": pending,
            "can_be_confirmed_for_other_proposal": reservation is None,
            "last_transfer": transfer_view,
        }

    def _proposal_view(
        self, conn: sqlite3.Connection, proposal: sqlite3.Row, now: float
    ) -> dict:
        parts = self._participants(conn, proposal["id"])
        holders = {p["holder_id"]: self._holder_by_id(conn, p["holder_id"]) for p in parts}
        items = {p["item_id"]: self._collectible(conn, p["item_id"]) for p in parts}
        confirmations = conn.execute(
            "SELECT * FROM confirmations WHERE proposal_id = ?", (proposal["id"],)
        ).fetchall()
        conf_map = {c["holder_id"]: c for c in confirmations}
        reservations = conn.execute(
            "SELECT * FROM reservations WHERE proposal_id = ?", (proposal["id"],)
        ).fetchall()
        reserved = {r["item_id"]: r for r in reservations}

        cycle = []
        participants = []
        n = len(parts)
        for idx, part in enumerate(parts):
            # Each participant hands over the item listed at their own
            # position and receives the item listed at the next position.
            giver = parts[(idx - 1) % n]
            holder = holders[part["holder_id"]]
            item = items[part["item_id"]]
            c = conf_map.get(part["holder_id"])
            receiving_item = parts[(idx + 1) % n]["item_id"]
            receiving_name = (
                items[receiving_item]["name"] if items.get(receiving_item) else None
            )
            cycle.append(
                {
                    "from_holder": part["holder_id"],
                    "from_holder_name": holder["name"] if holder else None,
                    "item_id": part["item_id"],
                    "item_name": item["name"] if item else None,
                    "to_holder": giver["holder_id"],
                    "to_holder_name": (
                        holders[giver["holder_id"]]["name"] if giver else None
                    ),
                }
            )
            participants.append(
                {
                    "position": part["position"],
                    "holder_id": part["holder_id"],
                    "holder_name": holder["name"] if holder else None,
                    "gives_item_id": part["item_id"],
                    "gives_item_name": item["name"] if item else None,
                    "receives_item_id": receiving_item,
                    "receives_item_name": receiving_name,
                    "receives_from_holder": parts[(idx + 1) % n]["holder_id"],
                    "confirmed_at": iso(c["confirmed_at"]) if c else None,
                    "confirmation_active": bool(c and c["released_at"] is None),
                    "released_at": iso(c["released_at"]) if c and c["released_at"] else None,
                    "item_reserved_here": part["item_id"] in reserved,
                    "item_still_held": bool(item and item["holder_id"] == part["holder_id"]),
                }
            )

        final_holders = []
        for part in parts:
            item = self._collectible(conn, part["item_id"])
            holder_name = None
            if item is not None:
                row = self._holder_by_id(conn, item["holder_id"])
                holder_name = row["name"] if row else None
            final_holders.append(
                {
                    "item_id": part["item_id"],
                    "holder_id": None if item is None else item["holder_id"],
                    "holder_name": holder_name,
                }
            )

        if proposal["status"] == SETTLED:
            confirmed_count = len(confirmations)
        elif proposal["status"] == OPEN:
            confirmed_count = sum(1 for c in confirmations if c["released_at"] is None)
        else:
            confirmed_count = 0
        return {
            "id": proposal["id"],
            "status": proposal["status"],
            "created_at": iso(proposal["created_at"]),
            "created_by": proposal["created_by"],
            "expires_at": iso(proposal["expires_at"]),
            "deadline_reached": now >= proposal["expires_at"],
            "participant_count": n,
            "confirmed_count": confirmed_count,
            "cycle": cycle,
            "participants": participants,
            "confirmations": [
                {
                    "holder_id": c["holder_id"],
                    "item_id": c["item_id"],
                    "confirmed_at": iso(c["confirmed_at"]),
                    "active": c["released_at"] is None,
                    "released_at": iso(c["released_at"]),
                    "release_reason": c["release_reason"],
                }
                for c in confirmations
            ],
            "outcome": {
                "status": proposal["status"],
                "code": proposal["reason_code"],
                "message": proposal["reason"],
                "decided_at": iso(proposal["settled_at"] or proposal["closed_at"]),
                "decided_by": proposal["closed_by"],
                "invalidated_by": proposal["invalidated_by"],
                "final_holders": final_holders,
            },
            "events": [
                {
                    "at": iso(e["at"]),
                    "kind": e["kind"],
                    "actor": e["actor"],
                    "data": json.loads(e["data"]),
                }
                for e in conn.execute(
                    "SELECT * FROM events WHERE proposal_id = ? ORDER BY id",
                    (proposal["id"],),
                ).fetchall()
            ],
        }

    # ------------------------------------------------------------------ #
    # Public operations (each opens its own serialized transaction)
    # ------------------------------------------------------------------ #

    def health(self) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            return {
                "status": "ok",
                "clock": self.clock.describe(),
                "proposals": {
                    s: conn.execute(
                        "SELECT COUNT(*) AS c FROM proposals WHERE status = ?", (s,)
                    ).fetchone()["c"]
                    for s in ("open", SETTLED, REJECTED, EXPIRED, INVALIDATED)
                },
                "loans": {
                    "active": conn.execute(
                        "SELECT COUNT(*) AS c FROM loans WHERE returned_at IS NULL"
                    ).fetchone()["c"],
                    "recalled": conn.execute(
                        "SELECT COUNT(*) AS c FROM loans "
                        "WHERE returned_at IS NULL AND recalled_at IS NOT NULL"
                    ).fetchone()["c"],
                    "overdue": conn.execute(
                        "SELECT COUNT(*) AS c FROM loans "
                        "WHERE returned_at IS NULL AND due_at <= ?",
                        (now,),
                    ).fetchone()["c"],
                    "pending_offers": conn.execute(
                        "SELECT COUNT(*) AS c FROM loan_offers WHERE status = 'pending'"
                    ).fetchone()["c"],
                },
            }

    def create_holder(self, name: str) -> dict:
        now = self._now()
        holder_id = "H-" + uuid.uuid4().hex[:12]
        token = secrets.token_urlsafe(24)
        with serialized_tx(self.db_path) as conn:
            conn.execute(
                "INSERT INTO holders (id, name, token, created_at) VALUES (?, ?, ?, ?)",
                (holder_id, name, token, now),
            )
        return {"id": holder_id, "name": name, "token": token, "created_at": iso(now)}

    def list_holders(self) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            return [
                {"id": r["id"], "name": r["name"]}
                for r in conn.execute("SELECT * FROM holders ORDER BY created_at, id")
            ]

    def create_collectible(self, token: str, item_id: str | None, name: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            holder = self._holder_by_token(conn, token)
            item_id = (item_id or "").strip() or ("C-" + uuid.uuid4().hex[:10])
            if self._collectible(conn, item_id) is not None:
                raise ApiError(409, "COLLECTIBLE_EXISTS", f"编号 {item_id} 已存在")
            conn.execute(
                "INSERT INTO collectibles (id, name, holder_id, created_at) VALUES (?, ?, ?, ?)",
                (item_id, name, holder["id"], now),
            )
            self._log(conn, now, "COLLECTIBLE_CREATED", actor=holder["id"], item=item_id)
            row = self._collectible(conn, item_id)
            return self._item_view(conn, row, now)

    def list_collectibles(self) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            rows = conn.execute("SELECT * FROM collectibles ORDER BY created_at, id").fetchall()
            return [self._item_view(conn, r, now) for r in rows]

    def get_collectible(self, item_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            row = self._collectible(conn, item_id)
            if row is None:
                raise ApiError(404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {item_id} 不存在")
            return self._item_view(conn, row, now)

    def collectible_history(self, item_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            item = self._collectible(conn, item_id)
            if item is None:
                raise ApiError(404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {item_id} 不存在")
            transfers = conn.execute(
                "SELECT * FROM transfers WHERE item_id = ? ORDER BY id", (item_id,)
            ).fetchall()
            history = []
            for t in transfers:
                prop = self._proposal(conn, t["proposal_id"])
                history.append(
                    {
                        "proposal_id": t["proposal_id"],
                        "from_holder": t["from_holder"],
                        "to_holder": t["to_holder"],
                        "at": iso(t["at"]),
                        "reason": {
                            "status": prop["status"] if prop else None,
                            "code": prop["reason_code"] if prop else None,
                            "message": prop["reason"] if prop else None,
                        },
                    }
                )
            return {
                "id": item["id"],
                "name": item["name"],
                "current_holder": item["holder_id"],
                "transfers": history,
                "pending_confirmation": self._item_view(conn, item, now)["pending_confirmation"],
            }

    def create_proposal(
        self,
        token: str,
        cycle: list[dict],
        expires_at: str | float | None,
        ttl_seconds: float | None,
    ) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            proposer = self._holder_by_token(conn, token)
            if not isinstance(cycle, list) or len(cycle) < 3:
                raise ApiError(
                    422, "CYCLE_TOO_SHORT", "循环方案至少需要三位不同持有人"
                )
            if expires_at is not None:
                try:
                    deadline = parse_epoch(expires_at)
                except (ValueError, TypeError) as exc:
                    raise ApiError(422, "INVALID_DEADLINE", f"截止时间无法解析: {exc}")
            else:
                deadline = now + float(ttl_seconds if ttl_seconds is not None else 86400.0)
            if deadline <= now:
                raise ApiError(422, "DEADLINE_IN_PAST", "截止时间必须晚于当前时间")

            holder_ids = [str(e.get("holder_id", "")) for e in cycle]
            item_ids = [str(e.get("item_id", "")) for e in cycle]
            if any(not h for h in holder_ids) or any(not i for i in item_ids):
                raise ApiError(422, "INVALID_CYCLE", "每个环节都必须给出 holder_id 和 item_id")
            if len(set(holder_ids)) != len(holder_ids):
                raise ApiError(422, "DUPLICATE_HOLDER", "持有人必须互不相同")
            if len(set(item_ids)) != len(item_ids):
                raise ApiError(422, "DUPLICATE_ITEM", "同一件收藏品不能在一个方案中出现两次")
            if proposer["id"] not in holder_ids:
                raise ApiError(
                    403,
                    "PROPOSER_NOT_IN_CYCLE",
                    "提案发起人必须是循环中的参与者",
                )

            # creation-time sanity check: every listed item is held by its
            # listed holder.  This is re-checked on every confirmation.
            for entry in cycle:
                holder = self._holder_by_id(conn, entry["holder_id"])
                if holder is None:
                    raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {entry['holder_id']} 不存在")
                item = self._collectible(conn, entry["item_id"])
                if item is None:
                    raise ApiError(
                        404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {entry['item_id']} 不存在"
                    )
                if item["holder_id"] != entry["holder_id"]:
                    raise ApiError(
                        409,
                        "NOT_CURRENT_HOLDER",
                        f"收藏品 {entry['item_id']} 当前持有人为 {item['holder_id']}，"
                        f"不是 {entry['holder_id']}",
                    )

            proposal_id = "P-" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO proposals (id, status, created_at, created_by, expires_at) "
                "VALUES (?, 'open', ?, ?, ?)",
                (proposal_id, now, proposer["id"], deadline),
            )
            for pos, entry in enumerate(cycle):
                conn.execute(
                    "INSERT INTO participants (proposal_id, position, holder_id, item_id) "
                    "VALUES (?, ?, ?, ?)",
                    (proposal_id, pos, entry["holder_id"], entry["item_id"]),
                )
            self._log(
                conn,
                now,
                "PROPOSAL_CREATED",
                proposal_id=proposal_id,
                actor=proposer["id"],
                participants=[
                    {"holder_id": e["holder_id"], "item_id": e["item_id"]}
                    for e in cycle
                ],
                expires_at=iso(deadline),
            )
            return self._proposal_view(conn, self._proposal(conn, proposal_id), now)

    def list_proposals(self, status: str | None) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            if status:
                rows = conn.execute(
                    "SELECT * FROM proposals WHERE status = ? ORDER BY created_at, id",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM proposals ORDER BY created_at, id"
                ).fetchall()
            return [self._proposal_view(conn, r, now) for r in rows]

    def get_proposal(self, proposal_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            row = self._proposal(conn, proposal_id)
            if row is None:
                raise ApiError(404, "PROPOSAL_NOT_FOUND", f"提案 {proposal_id} 不存在")
            return self._proposal_view(conn, row, now)

    def _closed_error(
        self, conn: sqlite3.Connection, proposal: sqlite3.Row, now: float, action: str
    ) -> ApiError:
        view = self._proposal_view(conn, proposal, now)
        return ApiError(
            409,
            "PROPOSAL_CLOSED",
            f"提案已经结束（{proposal['status']}），无法{action}",
            extra={"proposal": view},
        )

    def confirm(self, token: str, proposal_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            holder = self._holder_by_token(conn, token)
            row = self._proposal(conn, proposal_id)
            if row is None:
                raise ApiError(404, "PROPOSAL_NOT_FOUND", f"提案 {proposal_id} 不存在")
            self._sweep(conn, now)
            row = self._proposal(conn, proposal_id)
            if row["status"] != OPEN:
                raise self._closed_error(conn, row, now, "确认")

            part = conn.execute(
                "SELECT * FROM participants WHERE proposal_id = ? AND holder_id = ?",
                (proposal_id, holder["id"]),
            ).fetchone()
            if part is None:
                raise ApiError(
                    403,
                    "NOT_PARTICIPANT",
                    "只有方案内的参与者本人可以确认，不能替别人确认",
                )

            existing = conn.execute(
                "SELECT * FROM confirmations WHERE proposal_id = ? AND holder_id = ?",
                (proposal_id, holder["id"]),
            ).fetchone()
            if existing is not None and existing["released_at"] is None:
                raise ApiError(
                    409,
                    "ALREADY_CONFIRMED",
                    "你已经确认过该提案",
                    extra={"proposal": self._proposal_view(conn, row, now)},
                )

            item = self._collectible(conn, part["item_id"])
            if item is None or item["holder_id"] != holder["id"]:
                raise ApiError(
                    409,
                    "NOT_CURRENT_HOLDER",
                    f"收藏品 {part['item_id']} 已不在你名下，无法确认",
                    extra={"proposal": self._proposal_view(conn, row, now)},
                )

            # The cycle as a whole must still be consistent (defensive; sweep
            # already invalidates mismatching proposals).
            for other in self._participants(conn, proposal_id):
                other_item = self._collectible(conn, other["item_id"])
                if other_item is None or other_item["holder_id"] != other["holder_id"]:
                    raise ApiError(
                        409,
                        "CYCLE_STALE",
                        f"方案中的收藏品 {other['item_id']} 已不再由 "
                        f"{other['holder_id']} 持有，提案无法继续确认",
                        extra={"proposal": self._proposal_view(conn, row, now)},
                    )

            reservation = conn.execute(
                "SELECT * FROM reservations WHERE item_id = ?", (part["item_id"],)
            ).fetchone()
            if reservation is not None and reservation["proposal_id"] != proposal_id:
                other = self._proposal(conn, reservation["proposal_id"])
                other_view = self._proposal_view(conn, other, now) if other else None
                raise ApiError(
                    409,
                    "ITEM_RESERVED",
                    f"收藏品 {part['item_id']} 已被提案 "
                    f"{reservation['proposal_id']} 的确认锁定，不能再确认给其他方案",
                    extra={
                        "item_id": part["item_id"],
                        "reserved_by_proposal": reservation["proposal_id"],
                        "reserved_by_proposal_status": other["status"] if other else None,
                        "reserved_by_proposal_view": other_view,
                    },
                )

            # A previously released confirmation row for this holder may
            # still exist in the audit trail; clear it so re-confirming in an
            # open proposal never trips the primary key.
            conn.execute(
                "DELETE FROM confirmations WHERE proposal_id = ? AND holder_id = ? "
                "AND released_at IS NOT NULL",
                (proposal_id, holder["id"]),
            )
            conn.execute(
                "INSERT INTO confirmations (proposal_id, holder_id, item_id, confirmed_at) "
                "VALUES (?, ?, ?, ?)",
                (proposal_id, holder["id"], part["item_id"], now),
            )
            conn.execute(
                "INSERT INTO reservations (item_id, proposal_id, holder_id, reserved_at) "
                "VALUES (?, ?, ?, ?)",
                (part["item_id"], proposal_id, holder["id"], now),
            )
            self._log(
                conn,
                now,
                "CONFIRMED",
                proposal_id=proposal_id,
                actor=holder["id"],
                item=part["item_id"],
            )

            confirmed = conn.execute(
                "SELECT COUNT(*) AS c FROM confirmations "
                "WHERE proposal_id = ? AND released_at IS NULL",
                (proposal_id,),
            ).fetchone()["c"]
            settled = confirmed == len(self._participants(conn, proposal_id))
            if settled:
                self._settle(conn, row, now, holder["id"])
            return self._proposal_view(conn, self._proposal(conn, proposal_id), now)

    def _settle(
        self, conn: sqlite3.Connection, proposal: sqlite3.Row, now: float, actor: str
    ) -> None:
        pid = proposal["id"]
        parts = self._participants(conn, pid)
        n = len(parts)

        # Re-verify the full cycle immediately before committing ownership.
        for part in parts:
            item = self._collectible(conn, part["item_id"])
            if item is None or item["holder_id"] != part["holder_id"]:
                raise ApiError(
                    409,
                    "CYCLE_STALE",
                    "交割前复核失败：收藏品已不在原持有人名下",
                )
            active = conn.execute(
                "SELECT * FROM confirmations WHERE proposal_id = ? AND holder_id = ? "
                "AND released_at IS NULL",
                (pid, part["holder_id"]),
            ).fetchone()
            if active is None:
                raise ApiError(409, "MISSING_CONFIRMATION", "交割前复核失败：确认不完整")

        transfers = []
        for idx, part in enumerate(parts):
            # Cycle order is the *receive* order: the participant at position
            # idx receives the item listed at position idx + 1.  Therefore the
            # item at position idx goes to position idx - 1, whose "next" is
            # this position.
            receiver = parts[(idx - 1) % n]
            transfers.append(
                {
                    "item_id": part["item_id"],
                    "item_name": self._collectible(conn, part["item_id"])["name"],
                    "from_holder": part["holder_id"],
                    "to_holder": receiver["holder_id"],
                }
            )

        for t in transfers:
            conn.execute(
                "UPDATE collectibles SET holder_id = ? WHERE id = ?",
                (t["to_holder"], t["item_id"]),
            )
            conn.execute(
                "INSERT INTO transfers (item_id, from_holder, to_holder, proposal_id, at) "
                "VALUES (?, ?, ?, ?, ?)",
                (t["item_id"], t["from_holder"], t["to_holder"], pid, now),
            )
            # A swap changes *ownership* only.  Touring loans keep running with
            # the same custodians and deadlines; root-loan rights follow the
            # new owner and stale owner-level offers/return requests are voided.
            self._on_ownership_settled(
                conn, t["item_id"], t["from_holder"], t["to_holder"], now, pid
            )

        conn.execute("DELETE FROM reservations WHERE proposal_id = ?", (pid,))
        conn.execute(
            "UPDATE confirmations SET released_at = ?, release_reason = 'SETTLED' "
            "WHERE proposal_id = ?",
            (now, pid),
        )
        conn.execute(
            "UPDATE proposals SET status = 'settled', settled_at = ?, closed_at = ?, "
            "reason_code = 'ALL_CONFIRMED', reason = ?, closed_by = ?, invalidated_by = NULL "
            "WHERE id = ?",
            (
                now,
                now,
                f"全部 {n} 位参与者已确认，{n} 件收藏品已在同一事务内完成交割",
                actor,
                pid,
            ),
        )
        self._log(
            conn,
            now,
            "SETTLED",
            proposal_id=pid,
            actor=actor,
            code="ALL_CONFIRMED",
            transfers=transfers,
        )
        # A settlement may invalidate intersecting open proposals; release
        # their confirmations in this same transaction so the items become
        # immediately available elsewhere.
        self._scan_invalidations(conn, now)

    def _close_by_participant(
        self, token: str, proposal_id: str, code: str | None, require_confirmed: bool
    ) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            holder = self._holder_by_token(conn, token)
            row = self._proposal(conn, proposal_id)
            if row is None:
                raise ApiError(404, "PROPOSAL_NOT_FOUND", f"提案 {proposal_id} 不存在")
            self._sweep(conn, now)
            row = self._proposal(conn, proposal_id)
            if row["status"] != OPEN:
                raise self._closed_error(
                    conn, row, now, "撤回" if require_confirmed else "拒绝"
                )
            part = conn.execute(
                "SELECT * FROM participants WHERE proposal_id = ? AND holder_id = ?",
                (proposal_id, holder["id"]),
            ).fetchone()
            if part is None:
                raise ApiError(
                    403, "NOT_PARTICIPANT", "只有方案内的参与者可以拒绝或撤回"
                )
            confirmation = conn.execute(
                "SELECT * FROM confirmations WHERE proposal_id = ? AND holder_id = ? "
                "AND released_at IS NULL",
                (proposal_id, holder["id"]),
            ).fetchone()
            if require_confirmed and confirmation is None:
                raise ApiError(409, "NOT_CONFIRMED", "你尚未确认该提案，无法撤回")
            if code is None:
                code = (
                    "WITHDRAWN_BY_CONFIRMER"
                    if confirmation is not None
                    else "REJECTED_BY_PARTICIPANT"
                )
            if confirmation is not None:
                message = "参与者撤回自己的确认，整个提案结束，全部确认解除（尚未交割）"
            else:
                message = "参与者拒绝该提案，全部确认解除（尚未交割）"
            self._close(
                conn,
                row,
                REJECTED,
                code,
                message,
                now,
                actor=holder["id"],
            )
            self._release_all_confirmations(
                conn, proposal_id, now,
                "PROPOSAL_REJECTED" if confirmation is None else "CONFIRMATION_WITHDRAWN",
            )
            return self._proposal_view(conn, self._proposal(conn, proposal_id), now)

    def reject(self, token: str, proposal_id: str) -> dict:
        return self._close_by_participant(
            token, proposal_id, code=None, require_confirmed=False
        )

    def withdraw(self, token: str, proposal_id: str) -> dict:
        return self._close_by_participant(
            token, proposal_id, code="WITHDRAWN_BY_CONFIRMER", require_confirmed=True
        )

    # ------------------------------------------------------------------ #
    # Touring loans (借展)
    #
    # A *loan* row exists only after an offer is accepted, i.e. after the
    # physical item changes custodian.  Loans form a parent-linked chain per
    # item: the root loan (lender = owner) and each accepted re-loan.  Every
    # outstanding loan is one unfulfilled return obligation; a segment is
    # closed exactly once, when its borrower physically returns the item to
    # that segment's return receiver and the receiver accepts it.
    #
    # Freeze rule: when a loan is recalled or becomes overdue, that loan and
    # everything downstream stop accepting new offers / acceptances, but
    # returns remain possible.  The state is derived inside every transaction
    # and pending offers are also marked void eagerly by the sweep.
    # ------------------------------------------------------------------ #

    def _loan(self, conn: sqlite3.Connection, loan_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()

    def _active_loans(self, conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM loans WHERE item_id = ? AND returned_at IS NULL ORDER BY seq",
            (item_id,),
        ).fetchall()

    def _all_loans(self, conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM loans WHERE item_id = ? ORDER BY seq", (item_id,)
        ).fetchall()

    def _latest_active_loan(
        self, conn: sqlite3.Connection, item_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM loans WHERE item_id = ? AND returned_at IS NULL "
            "ORDER BY seq DESC LIMIT 1",
            (item_id,),
        ).fetchone()

    def _custodian_id(self, conn: sqlite3.Connection, item: sqlite3.Row) -> str:
        """Who physically holds the item right now: last borrower or owner."""
        latest = self._latest_active_loan(conn, item["id"])
        return latest["borrower_id"] if latest is not None else item["holder_id"]

    def _is_root(self, loan: sqlite3.Row) -> bool:
        return loan["parent_loan_id"] is None

    def _return_receiver_id(
        self, conn: sqlite3.Connection, item: sqlite3.Row, loan: sqlite3.Row
    ) -> str:
        """Who may accept the return of this segment.

        For re-loans it is always the snapshot lender (the previous custodian).
        For the root loan recall and return-receive rights follow ownership:
        whoever currently owns the item receives the final return.
        """
        if self._is_root(loan):
            return item["holder_id"]
        return loan["lender_id"]

    def _chain_is_frozen(
        self, conn: sqlite3.Connection, loans: list[sqlite3.Row], now: float
    ) -> bool:
        """True if any active segment (ancestor or self) is recalled/overdue."""
        for loan in loans:
            if loan["recalled_at"] is not None or now >= loan["due_at"]:
                return True
        return False

    def _void_offer(
        self,
        conn: sqlite3.Connection,
        offer: sqlite3.Row,
        now: float,
        reason: str,
        actor: str | None = None,
    ) -> None:
        if offer["status"] != OFFER_PENDING:
            return
        conn.execute(
            "UPDATE loan_offers SET status = 'void', responded_at = ?, void_reason = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, reason, offer["id"]),
        )
        self._log(
            conn,
            now,
            "LOAN_OFFER_VOID",
            actor=actor,
            item=offer["item_id"],
            offer=offer["id"],
            reason=reason,
            to_holder=offer["to_holder_id"],
        )

    def _void_return_request(
        self,
        conn: sqlite3.Connection,
        req: sqlite3.Row,
        now: float,
        reason: str,
        actor: str | None = None,
    ) -> None:
        if req["status"] != RETURN_PENDING:
            return
        conn.execute(
            "UPDATE loan_return_requests SET status = 'void', void_reason = ? "
            "WHERE id = ? AND status = 'pending'",
            (reason, req["id"]),
        )
        self._log(
            conn,
            now,
            "LOAN_RETURN_REQUEST_VOID",
            actor=actor,
            item=req["item_id"],
            request=req["id"],
            loan=req["loan_id"],
            reason=reason,
        )

    def _sweep_loans(self, conn: sqlite3.Connection, now: float) -> dict:
        """Expire due offers and freeze subtrees of recalled/overdue loans.

        Deterministic and idempotent: every request transaction starts here,
        so an expired offer can never be accepted and an overdue segment can
        never spawn new lending, regardless of which request observes time.
        """
        expired_offers = []
        for offer in conn.execute(
            "SELECT * FROM loan_offers WHERE status = 'pending' AND expires_at <= ? "
            "ORDER BY created_at, id",
            (now,),
        ).fetchall():
            conn.execute(
                "UPDATE loan_offers SET status = 'expired', responded_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (now, offer["id"]),
            )
            self._log(
                conn, now, "LOAN_OFFER_EXPIRED",
                item=offer["item_id"], offer=offer["id"],
                to_holder=offer["to_holder_id"], deadline=iso(offer["expires_at"]),
            )
            expired_offers.append(offer["id"])

        frozen_loans = []
        frozen_offers = []
        overdue_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM loans WHERE returned_at IS NULL AND due_at <= ? ORDER BY seq",
                (now,),
            ).fetchall()
        ]
        recalled_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM loans WHERE returned_at IS NULL AND recalled_at IS NOT NULL"
            ).fetchall()
        ]
        freeze_roots = set(overdue_ids) | set(recalled_ids)
        if freeze_roots:
            item_ids = [
                r["item_id"]
                for r in conn.execute(
                    "SELECT DISTINCT item_id FROM loans WHERE id IN (%s)"
                    % ",".join("?" * len(freeze_roots)),
                    tuple(freeze_roots),
                ).fetchall()
            ]
            for item_id in item_ids:
                active = self._active_loans(conn, item_id)
                if not self._chain_is_frozen(conn, active, now):
                    continue
                for loan in active:
                    if loan["recalled_at"] is None and now < loan["due_at"]:
                        # A descendant of a frozen segment: not itself overdue
                        # or recalled, but new lending from its custody stops.
                        frozen_loans.append(loan["id"])
                # Every still-pending offer for this item becomes unusable:
                # the chain as a whole is frozen.
                for offer in conn.execute(
                    "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending'",
                    (item_id,),
                ).fetchall():
                    reason = (
                        REASON_RECALLED
                        if any(
                            l["id"] in recalled_ids or l["recalled_at"] is not None
                            for l in active
                        )
                        else REASON_CHAIN_FROZEN
                    )
                    self._void_offer(conn, offer, now, reason)
                    frozen_offers.append(offer["id"])
        return {
            "loan_offers_expired": expired_offers,
            "loan_chains_frozen": frozen_loans,
            "loan_offers_frozen": frozen_offers,
        }

    def _on_ownership_settled(
        self,
        conn: sqlite3.Connection,
        item_id: str,
        old_owner: str,
        new_owner: str,
        now: float,
        proposal_id: str,
    ) -> None:
        """Reconcile loan state after a swap settlement changes ownership.

        * The physical item never moves: active loans, their deadlines and
          their return obligations are untouched.
        * Root-loan recall / return-receive rights follow the new owner.
        * A return request already sent to the *old* owner for the root loan
          becomes void, even if ownership later moves back.
        * When the item was not on loan, pending offers the old owner had made
          as owner-custodian are void (the new owner now holds the item).
        """
        item = self._collectible(conn, item_id)
        active = self._active_loans(conn, item_id)
        if not active:
            for offer in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending'",
                (item_id,),
            ).fetchall():
                self._void_offer(
                    conn, offer, now, REASON_OWNERSHIP_CHANGED, actor=new_owner
                )
            return

        root = active[0]
        for req in conn.execute(
            "SELECT * FROM loan_return_requests WHERE loan_id = ? AND status = 'pending'",
            (root["id"],),
        ).fetchall():
            self._void_return_request(
                conn, req, now, REASON_OWNERSHIP_CHANGED, actor=new_owner
            )
        # Defensive: an owner-level offer could only remain pending while no
        # loan exists, but never let one survive an ownership handoff.
        for offer in conn.execute(
            "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending' "
            "AND custody_loan_id IS NULL",
            (item_id,),
        ).fetchall():
            self._void_offer(
                conn, offer, now, REASON_OWNERSHIP_CHANGED, actor=new_owner
            )
        self._log(
            conn, now, "LOAN_OWNERSHIP_TRANSFERRED",
            actor=new_owner, item=item_id, proposal=proposal_id,
            old_owner=old_owner, new_owner=new_owner,
            active_segments=len(active),
        )

    # -- presentation ------------------------------------------------------- #

    def _offer_view(self, conn: sqlite3.Connection, offer: sqlite3.Row, now: float) -> dict:
        to = self._holder_by_id(conn, offer["to_holder_id"])
        frm = self._holder_by_id(conn, offer["from_holder_id"])
        parent = (
            self._loan(conn, offer["parent_loan_id"])
            if offer["parent_loan_id"] is not None
            else None
        )
        return {
            "id": offer["id"],
            "item_id": offer["item_id"],
            "from_holder": {"id": offer["from_holder_id"], "name": frm["name"] if frm else None},
            "to_holder": {"id": offer["to_holder_id"], "name": to["name"] if to else None},
            "parent_loan_id": offer["parent_loan_id"],
            "custody_loan_id": offer["custody_loan_id"],
            "kind": "reloan" if offer["parent_loan_id"] is not None else "loan",
            "status": offer["status"],
            "created_at": iso(offer["created_at"]),
            "expires_at": iso(offer["expires_at"]),
            "deadline_reached": now >= offer["expires_at"],
            "responded_at": iso(offer["responded_at"]),
            "accepted_loan_id": offer["accepted_loan_id"],
            "void_reason": offer["void_reason"],
            "parent_due_at": iso(parent["due_at"]) if parent else None,
        }

    def _loan_view(self, conn: sqlite3.Connection, item: sqlite3.Row, loan: sqlite3.Row, now: float) -> dict:
        lender = self._holder_by_id(conn, loan["lender_id"])
        borrower = self._holder_by_id(conn, loan["borrower_id"])
        receiver_id = self._return_receiver_id(conn, item, loan)
        receiver = self._holder_by_id(conn, receiver_id)
        active = self._active_loans(conn, loan["item_id"])
        frozen = self._chain_is_frozen(conn, active, now)
        overdue = now >= loan["due_at"]
        pending_req = conn.execute(
            "SELECT * FROM loan_return_requests WHERE loan_id = ? AND status = 'pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (loan["id"],),
        ).fetchone()
        pending_offers = [
            self._offer_view(conn, o, now)
            for o in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending' "
                "AND parent_loan_id IS ? ORDER BY created_at",
                (loan["item_id"], loan["id"]),
            ).fetchall()
        ]
        return {
            "id": loan["id"],
            "item_id": loan["item_id"],
            "seq": loan["seq"],
            "parent_loan_id": loan["parent_loan_id"],
            "custody_loan_id": loan["custody_loan_id"],
            "is_root": self._is_root(loan),
            "lender": {"id": loan["lender_id"], "name": lender["name"] if lender else None},
            "borrower": {"id": loan["borrower_id"], "name": borrower["name"] if borrower else None},
            "created_at": iso(loan["created_at"]),
            "due_at": iso(loan["due_at"]),
            "overdue": overdue,
            "recalled_at": iso(loan["recalled_at"]),
            "recalled": loan["recalled_at"] is not None,
            "returned_at": iso(loan["returned_at"]),
            "status": "returned" if loan["returned_at"] is not None else "active",
            "frozen": frozen and loan["returned_at"] is None,
            "return_receiver": {
                "id": receiver_id,
                "name": receiver["name"] if receiver else None,
            },
            "return_receiver_follows_ownership": self._is_root(loan),
            "pending_return_request": (
                {
                    "id": pending_req["id"],
                    "to_holder_id": pending_req["to_holder_id"],
                    "requested_by": pending_req["requested_by"],
                    "created_at": iso(pending_req["created_at"]),
                }
                if pending_req is not None
                else None
            ),
            "pending_offers": pending_offers,
        }

    def _loan_chain_view(self, conn: sqlite3.Connection, item_id: str, now: float) -> dict:
        item = self._collectible(conn, item_id)
        if item is None:
            raise ApiError(404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {item_id} 不存在")
        all_loans = self._all_loans(conn, item_id)
        active = [l for l in all_loans if l["returned_at"] is None]
        latest = active[-1] if active else None
        custodian_id = latest["borrower_id"] if latest is not None else item["holder_id"]
        frozen = self._chain_is_frozen(conn, active, now)
        obligations = [self._loan_view(conn, item, l, now) for l in active]

        next_handoff = None
        if latest is not None:
            receiver_id = self._return_receiver_id(conn, item, latest)
            receiver = self._holder_by_id(conn, receiver_id)
            pending_req = conn.execute(
                "SELECT * FROM loan_return_requests WHERE loan_id = ? AND status = 'pending' "
                "ORDER BY created_at DESC LIMIT 1",
                (latest["id"],),
            ).fetchone()
            custodian = self._holder_by_id(conn, custodian_id)
            next_handoff = {
                "type": "return",
                "item_id": item_id,
                "from_holder": {
                    "id": custodian_id,
                    "name": custodian["name"] if custodian else None,
                },
                "to_holder": {
                    "id": receiver_id,
                    "name": receiver["name"] if receiver else None,
                },
                "loan_id": latest["id"],
                "return_request_id": pending_req["id"] if pending_req else None,
                "return_request_pending": pending_req is not None,
                "instruction": (
                    "还物请求已发出，等待接收方本人接收"
                    if pending_req is not None
                    else "实际保管人应发起还物，交给该接收方并由其本人接收"
                ),
            }

        offers = [
            self._offer_view(conn, o, now)
            for o in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? ORDER BY created_at, id",
                (item_id,),
            ).fetchall()
        ]
        return_requests = [
            {
                "id": r["id"],
                "loan_id": r["loan_id"],
                "to_holder_id": r["to_holder_id"],
                "requested_by": r["requested_by"],
                "status": r["status"],
                "created_at": iso(r["created_at"]),
                "completed_at": iso(r["completed_at"]),
                "void_reason": r["void_reason"],
            }
            for r in conn.execute(
                "SELECT * FROM loan_return_requests WHERE item_id = ? ORDER BY created_at, id",
                (item_id,),
            ).fetchall()
        ]
        owner = self._holder_by_id(conn, item["holder_id"])
        custodian = self._holder_by_id(conn, custodian_id)
        return {
            "item_id": item_id,
            "on_loan": bool(active),
            "owner": {"id": item["holder_id"], "name": owner["name"] if owner else None},
            "custodian": {
                "id": custodian_id,
                "name": custodian["name"] if custodian else None,
            },
            "frozen": frozen,
            "obligation_count": len(active),
            "obligations": obligations,
            "next_handoff": next_handoff,
            "loans": [self._loan_view(conn, item, l, now) for l in all_loans],
            "offers": offers,
            "return_requests": return_requests,
        }

    # -- public loan operations -------------------------------------------- #

    def create_loan_offer(
        self,
        token: str,
        item_id: str,
        to_holder_id: str,
        expires_at: str | float | None,
        ttl_seconds: float | None,
    ) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            actor = self._holder_by_token(conn, token)
            item = self._collectible(conn, item_id)
            if item is None:
                raise ApiError(404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {item_id} 不存在")
            target = self._holder_by_id(conn, to_holder_id)
            if target is None:
                raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {to_holder_id} 不存在")
            if target["id"] == actor["id"]:
                raise ApiError(422, "CANNOT_LEND_TO_SELF", "不能向自己发起借出或转借")

            custodian_id = self._custodian_id(conn, item)
            if actor["id"] != custodian_id:
                raise ApiError(
                    403,
                    "NOT_CUSTODIAN",
                    f"只有当前实际保管人 {custodian_id} 才能发起借出/转借",
                )

            active = self._active_loans(conn, item_id)
            if self._chain_is_frozen(conn, active, now):
                raise ApiError(
                    409,
                    "LOAN_CHAIN_FROZEN",
                    "该借展链已被召回或已逾期，不能再发起新的借出/转借（仍可还物）",
                )

            # A member cannot become a borrower twice in an unsettled chain.
            chain_borrowers = {l["borrower_id"] for l in active}
            if target["id"] in chain_borrowers:
                raise ApiError(
                    409,
                    "BORROWER_ALREADY_IN_CHAIN",
                    "该成员已经在尚未归还的借展链中担任过借方，不能再次成为借方",
                )

            parent = active[-1] if active else None
            custody_loan_id = parent["id"] if parent is not None else None
            upper_bound = parent["due_at"] if parent is not None else None

            if expires_at is not None:
                try:
                    deadline = parse_epoch(expires_at)
                except (ValueError, TypeError) as exc:
                    raise ApiError(422, "INVALID_DEADLINE", f"归还期限无法解析: {exc}")
            else:
                deadline = now + float(ttl_seconds if ttl_seconds is not None else 86400.0)
            if deadline <= now:
                raise ApiError(422, "DEADLINE_IN_PAST", "归还期限必须晚于当前时间")
            if upper_bound is not None and deadline > upper_bound:
                raise ApiError(
                    422,
                    "DEADLINE_EXCEEDS_PARENT",
                    f"转借的归还期限不得晚于上一段保管期（{iso(upper_bound)}）",
                )

            duplicate = conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND to_holder_id = ? "
                "AND status = 'pending' AND custody_loan_id IS ?",
                (item_id, target["id"], custody_loan_id),
            ).fetchone()
            if duplicate is not None:
                raise ApiError(
                    409,
                    "OFFER_ALREADY_PENDING",
                    "本段保管期内已向该成员发出过尚未处理的邀约",
                )

            offer_id = "L-" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO loan_offers (id, item_id, from_holder_id, to_holder_id, "
                "parent_loan_id, custody_loan_id, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    offer_id, item_id, actor["id"], target["id"],
                    parent["id"] if parent is not None else None,
                    custody_loan_id, now, deadline,
                ),
            )
            self._log(
                conn, now,
                "LOAN_OFFER_CREATED",
                actor=actor["id"], item=item_id, offer=offer_id,
                to_holder=target["id"],
                offer_kind="reloan" if parent is not None else "loan",
                expires_at=iso(deadline),
                parent_loan=parent["id"] if parent is not None else None,
            )
            return self._offer_view(
                conn,
                conn.execute("SELECT * FROM loan_offers WHERE id = ?", (offer_id,)).fetchone(),
                now,
            )

    def accept_loan_offer(self, token: str, offer_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            offer = conn.execute(
                "SELECT * FROM loan_offers WHERE id = ?", (offer_id,)
            ).fetchone()
            if offer is None:
                raise ApiError(404, "LOAN_OFFER_NOT_FOUND", f"借出请求 {offer_id} 不存在")
            if offer["to_holder_id"] != holder["id"]:
                raise ApiError(
                    403,
                    "NOT_OFFER_RECIPIENT",
                    "只有借出请求的接收人本人接受才算交接",
                )
            if offer["status"] != OFFER_PENDING:
                raise ApiError(
                    409,
                    "OFFER_CLOSED",
                    f"借出请求已结束（{offer['status']}），无法接受",
                    extra={"offer": self._offer_view(conn, offer, now)},
                )
            if now >= offer["expires_at"]:
                # Sweep normally finalises this first; keep the guard explicit.
                conn.execute(
                    "UPDATE loan_offers SET status = 'expired', responded_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (now, offer_id),
                )
                raise ApiError(
                    409,
                    "OFFER_EXPIRED",
                    "借出请求的归还期限已到，请求失效",
                )

            item = self._collectible(conn, offer["item_id"])
            active = self._active_loans(conn, item["id"])
            if self._chain_is_frozen(conn, active, now):
                self._void_offer(conn, offer, now, REASON_CHAIN_FROZEN, actor=holder["id"])
                raise ApiError(
                    409,
                    "LOAN_CHAIN_FROZEN",
                    "该借展链已被召回或已逾期，待接受的交接不能生效",
                )

            custodian_id = self._custodian_id(conn, item)
            if offer["from_holder_id"] != custodian_id:
                self._void_offer(
                    conn, offer, now, REASON_SUPERSEDED_HANDOFF, actor=holder["id"]
                )
                raise ApiError(
                    409,
                    "OFFER_SUPERSEDED",
                    "实物已不在邀约发起人手里，该邀约已作废",
                )

            chain_borrowers = {l["borrower_id"] for l in active}
            if holder["id"] in chain_borrowers:
                self._void_offer(
                    conn, offer, now, REASON_BORROWER_IN_CHAIN, actor=holder["id"]
                )
                raise ApiError(
                    409,
                    "BORROWER_ALREADY_IN_CHAIN",
                    "该成员已经在尚未归还的借展链中担任过借方",
                )

            parent = active[-1] if active else None
            if (offer["parent_loan_id"] or None) != (parent["id"] if parent else None):
                self._void_offer(
                    conn, offer, now, REASON_SUPERSEDED_HANDOFF, actor=holder["id"]
                )
                raise ApiError(
                    409,
                    "OFFER_SUPERSEDED",
                    "邀约对应的保管期已经结束，邀约作废",
                )
            if parent is not None and now >= parent["due_at"]:
                self._void_offer(conn, offer, now, REASON_CHAIN_FROZEN, actor=holder["id"])
                raise ApiError(409, "LOAN_CHAIN_FROZEN", "上一段保管期已逾期，交接不能生效")

            next_seq = (
                conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) + 1 AS s FROM loans WHERE item_id = ?",
                    (item["id"],),
                ).fetchone()["s"]
            )
            loan_id = "LN-" + uuid.uuid4().hex[:12]
            try:
                conn.execute(
                    "INSERT INTO loans (id, item_id, seq, parent_loan_id, lender_id, "
                    "borrower_id, created_at, due_at, custody_loan_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        loan_id, item["id"], next_seq,
                        parent["id"] if parent is not None else None,
                        custodian_id, holder["id"], now, offer["expires_at"],
                        parent["id"] if parent is not None else None,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(
                    409, "HANDOFF_ALREADY_COMPLETED",
                    "本段保管期已有一次交接成功，不能再次交接",
                ) from exc

            conn.execute(
                "UPDATE loan_offers SET status = 'accepted', responded_at = ?, "
                "accepted_loan_id = ? WHERE id = ?",
                (now, loan_id, offer_id),
            )

            # The physical item changed hands: every other still-pending offer
            # made in the same custody period is dead forever -- even one that
            # later comes back to the same custodian.
            for other in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending' "
                "AND custody_loan_id IS ?",
                (item["id"], offer["custody_loan_id"]),
            ).fetchall():
                self._void_offer(
                    conn, other, now, REASON_SUPERSEDED_HANDOFF, actor=holder["id"]
                )

            # A return request awaiting the previous custodian can no longer
            # be received: the item just moved further down the chain.
            if parent is not None:
                for req in conn.execute(
                    "SELECT * FROM loan_return_requests WHERE loan_id = ? "
                    "AND status = 'pending'",
                    (parent["id"],),
                ).fetchall():
                    self._void_return_request(
                        conn, req, now, REASON_SUPERSEDED_HANDOFF, actor=holder["id"]
                    )

            self._log(
                conn, now,
                "LOAN_HANDOFF_ACCEPTED",
                actor=holder["id"], item=item["id"], offer=offer_id, loan=loan_id,
                offer_kind="reloan" if parent is not None else "loan",
                from_holder=custodian_id, to_holder=holder["id"],
                due_at=iso(offer["expires_at"]),
            )
            loan = self._loan(conn, loan_id)
            return self._loan_view(conn, item, loan, now)

    def recall_loan(self, token: str, loan_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            loan = self._loan(conn, loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"借展 {loan_id} 不存在")
            if loan["returned_at"] is not None:
                raise ApiError(409, "LOAN_CLOSED", "该段借展已经归还结束，无法召回")
            item = self._collectible(conn, loan["item_id"])

            if self._is_root(loan):
                # Root recall rights follow current ownership.
                if holder["id"] != item["holder_id"]:
                    raise ApiError(
                        403, "NOT_RECALL_AUTHORIZED",
                        "只有藏品当前所有人能召回最初一笔借出（权利随所有权移交）",
                    )
            elif holder["id"] != loan["lender_id"]:
                raise ApiError(
                    403, "NOT_RECALL_AUTHORIZED",
                    "只有该笔借出的出借方本人可以召回",
                )

            if loan["recalled_at"] is not None:
                raise ApiError(
                    409, "LOAN_ALREADY_RECALLED",
                    "该笔借出已经召回；其下游新借出与待接受借出均已停止，仍可还物",
                )

            conn.execute(
                "UPDATE loans SET recalled_at = ? WHERE id = ?", (now, loan_id)
            )
            # Stop every pending offer in the frozen subtree (this loan and
            # everything downstream).  Returns stay allowed.
            for offer in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending'",
                (loan["item_id"],),
            ).fetchall():
                self._void_offer(conn, offer, now, REASON_RECALLED, actor=holder["id"])
            self._log(
                conn, now, "LOAN_RECALLED",
                actor=holder["id"], item=loan["item_id"], loan=loan_id,
            )
            return self._loan_view(
                conn, item, self._loan(conn, loan_id), now
            )

    def request_return(self, token: str, loan_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            loan = self._loan(conn, loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"借展 {loan_id} 不存在")
            if loan["returned_at"] is not None:
                raise ApiError(409, "LOAN_CLOSED", "该段借展已经归还结束")
            item = self._collectible(conn, loan["item_id"])

            latest = self._latest_active_loan(conn, item["id"])
            if latest is None or latest["id"] != loan["id"]:
                raise ApiError(
                    409,
                    "NOT_LATEST_LOAN",
                    "还物只能针对最近一笔生效借出；请先结清其下游段落",
                )
            custodian_id = self._custodian_id(conn, item)
            if holder["id"] != custodian_id:
                raise ApiError(
                    403,
                    "NOT_CUSTODIAN",
                    "只有实际保管人可以发起还物",
                )

            receiver_id = self._return_receiver_id(conn, item, loan)
            existing = conn.execute(
                "SELECT * FROM loan_return_requests WHERE loan_id = ? AND status = 'pending'",
                (loan_id,),
            ).fetchone()
            if existing is not None:
                raise ApiError(
                    409,
                    "RETURN_REQUEST_ALREADY_PENDING",
                    "该段已有待接收的还物请求",
                    extra={"return_request_id": existing["id"]},
                )

            req_id = "RR-" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO loan_return_requests (id, loan_id, item_id, to_holder_id, "
                "requested_by, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (req_id, loan_id, item["id"], receiver_id, holder["id"], now),
            )
            self._log(
                conn, now, "LOAN_RETURN_REQUESTED",
                actor=holder["id"], item=item["id"], loan=loan_id,
                request=req_id, to_holder=receiver_id,
            )
            return {
                "id": req_id,
                "loan_id": loan_id,
                "item_id": item["id"],
                "to_holder_id": receiver_id,
                "requested_by": holder["id"],
                "status": RETURN_PENDING,
                "created_at": iso(now),
            }

    def accept_return(self, token: str, request_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            req = conn.execute(
                "SELECT * FROM loan_return_requests WHERE id = ?", (request_id,)
            ).fetchone()
            if req is None:
                raise ApiError(
                    404, "RETURN_REQUEST_NOT_FOUND", f"还物请求 {request_id} 不存在"
                )
            if req["status"] != RETURN_PENDING:
                raise ApiError(
                    409, "RETURN_REQUEST_CLOSED",
                    f"还物请求已结束（{req['status']}）",
                )
            if req["to_holder_id"] != holder["id"]:
                raise ApiError(
                    403, "NOT_RETURN_RECEIVER",
                    "只有还物接收方本人接收才能完成还物",
                )

            loan = self._loan(conn, req["loan_id"])
            if loan is None or loan["returned_at"] is not None:
                conn.execute(
                    "UPDATE loan_return_requests SET status = 'void', void_reason = ? "
                    "WHERE id = ? AND status = 'pending'",
                    ("LOAN_CLOSED", request_id),
                )
                raise ApiError(409, "LOAN_CLOSED", "对应借展段已结束，还物请求作废")

            item = self._collectible(conn, req["item_id"])
            latest = self._latest_active_loan(conn, item["id"])
            if latest is None or latest["id"] != loan["id"]:
                self._void_return_request(
                    conn, req, now, REASON_SUPERSEDED_HANDOFF, actor=holder["id"]
                )
                raise ApiError(
                    409, "NOT_LATEST_LOAN",
                    "该段不是最近一笔生效借出，还物请求作废",
                )
            receiver_id = self._return_receiver_id(conn, item, loan)
            if receiver_id != holder["id"] or req["to_holder_id"] != receiver_id:
                # Root-loan receiver follows ownership: an ownership move after
                # the request was made voids it at settlement time anyway.
                self._void_return_request(
                    conn, req, now, REASON_OWNERSHIP_CHANGED, actor=holder["id"]
                )
                raise ApiError(
                    409, "RETURN_RECEIVER_CHANGED",
                    "还物接收方已变化（所有权移交），原还物请求失效",
                )

            conn.execute(
                "UPDATE loans SET returned_at = ? WHERE id = ?", (now, loan["id"])
            )
            conn.execute(
                "UPDATE loan_return_requests SET status = 'completed', completed_at = ? "
                "WHERE id = ?",
                (now, request_id),
            )
            # Any offers that were still dangling for this custody period are
            # moot: the custodian physically gave the item back.
            for offer in conn.execute(
                "SELECT * FROM loan_offers WHERE item_id = ? AND status = 'pending' "
                "AND custody_loan_id IS ?",
                (item["id"], loan["id"]),
            ).fetchall():
                self._void_offer(
                    conn, offer, now, REASON_SUPERSEDED_RETURN, actor=holder["id"]
                )
            self._log(
                conn, now, "LOAN_RETURN_COMPLETED",
                actor=holder["id"], item=item["id"], loan=loan["id"],
                request=request_id, from_holder=loan["borrower_id"],
                to_holder=receiver_id,
            )
            return self._loan_chain_view(conn, item["id"], now)

    def get_loan_chain(self, item_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            return self._loan_chain_view(conn, item_id, now)

    def get_loan(self, loan_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            loan = self._loan(conn, loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"借展 {loan_id} 不存在")
            item = self._collectible(conn, loan["item_id"])
            return self._loan_view(conn, item, loan, now)

    def list_loan_offers(self, item_id: str | None, status_filter: str | None) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            sql = "SELECT * FROM loan_offers"
            clauses = []
            params: list = []
            if item_id is not None:
                clauses.append("item_id = ?")
                params.append(item_id)
            if status_filter is not None:
                clauses.append("status = ?")
                params.append(status_filter)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY created_at, id"
            return [
                self._offer_view(conn, o, now)
                for o in conn.execute(sql, tuple(params)).fetchall()
            ]

    def tick(self) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            swept = self._sweep(conn, now)
        return {"now": iso(now), **swept}
