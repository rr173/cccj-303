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
8. Two profiles that the same member registered can be merged after proving
   control of both tokens.  The kept account inherits ownership, custody and
   every outstanding loan responsibility; the disabled token stops working,
   its open proposals/handoffs are voided, and its id still resolves to the
   surviving account.  Historical participant ids are never rewritten.

Concurrency: each operation runs in a ``BEGIN IMMEDIATE`` SQLite transaction
(``service.serialized_tx``), which gives one global linearization point for
competing confirmations, settlements, merges, handoffs and deadline expiries.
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
REASON_HOLDER_MERGED = "HOLDER_MERGED"

# Holder profile lifecycle.  A merged-away profile keeps its id for history but
# can no longer authenticate or take part in new business.
HOLDER_ACTIVE = "active"
HOLDER_MERGED = "merged"

# How a return segment was closed.  A normal return is a physical handoff; a
# merge can make both sides of one segment belong to the same account, in which
# case that account closes the segment when its turn comes.
COMPLETION_HANDOFF = "HANDOFF"
COMPLETION_SAME_ACCOUNT = "SAME_ACCOUNT_AFTER_MERGE"

# Guarantee points (担保积分).  Points are internal scrip with no payment path.
CLAIM_WINDOW_SECONDS = 48 * 3600

ESCROW_FROZEN = "frozen"
ESCROW_RELEASED = "released"
ESCROW_RESOLVED = "resolved"
CLAIM_OPEN = "open"
CLAIM_APPROVED = "approved"
CLAIM_REJECTED = "rejected"

# Ledger entry kinds.  Every amount stored is a positive integer; the signed
# contribution to an account's balance is encoded by ``kind``.
LEDGER_GRANT = "grant"      # +points, issued by a trustee
LEDGER_FREEZE = "freeze"    # -available, moved into a segment escrow
LEDGER_RELEASE = "release"  # +available, escrow unfrozen back to the borrower
LEDGER_PAYOUT = "payout"    # +available, approved claim paid to the return receiver
LEDGER_REFUND = "refund"    # +available, remainder returned to the borrower

# Why an escrow was released without a trustee decision.
RELEASE_NO_CLAIM = "NO_CLAIM_WITHIN_48H"
RELEASE_SAME_ACCOUNT = "SAME_ACCOUNT_AFTER_MERGE"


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
        if row["status"] == HOLDER_MERGED:
            current = self._account_id(conn, row["id"])
            raise ApiError(
                403,
                "HOLDER_MERGED",
                "该账户已因合档停用，令牌不能再用于任何操作；请使用保留账户的令牌",
                extra={
                    "merged_holder_id": row["id"],
                    "merged_into": row["merged_into"],
                    "current_account_id": current,
                },
            )
        return row

    def _raw_holder_by_token(self, conn: sqlite3.Connection, token: str | None) -> sqlite3.Row:
        """Look up a token without the active-account gate (used by merge)."""
        if not token:
            raise ApiError(401, "MISSING_TOKEN", "缺少令牌")
        row = conn.execute("SELECT * FROM holders WHERE token = ?", (token,)).fetchone()
        if row is None:
            raise ApiError(401, "INVALID_TOKEN", "持有人令牌无效")
        return row

    def _holder_by_id(self, conn: sqlite3.Connection, holder_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM holders WHERE id = ?", (holder_id,)).fetchone()

    def _account_id(self, conn: sqlite3.Connection, holder_id: str | None) -> str | None:
        """Resolve a (possibly merged-away) profile id to the active account.

        Historical rows keep the profile id they were written with; current
        rights (ownership, custody, return obligations, recall) always resolve
        through this chain, so an old id finds the account that is still
        effective today even after several chained merges.
        """
        if holder_id is None:
            return None
        seen: set[str] = set()
        current = holder_id
        while current is not None and current not in seen:
            seen.add(current)
            row = conn.execute(
                "SELECT status, merged_into FROM holders WHERE id = ?", (current,)
            ).fetchone()
            if row is None or not row["merged_into"]:
                return current
            current = row["merged_into"]
        return current

    def _account(self, conn: sqlite3.Connection, holder_id: str | None) -> sqlite3.Row | None:
        return self._holder_by_id(conn, self._account_id(conn, holder_id))

    def _holder_ref(
        self, conn: sqlite3.Connection, holder_id: str | None
    ) -> dict | None:
        """Snapshot identity of a historical row plus the account that may act now."""
        if holder_id is None:
            return None
        profile = self._holder_by_id(conn, holder_id)
        account_id = self._account_id(conn, holder_id)
        account = self._holder_by_id(conn, account_id)
        return {
            "id": holder_id,
            "name": profile["name"] if profile else None,
            "account_id": account_id,
            "account_name": account["name"] if account else None,
            "merged": bool(account_id and account_id != holder_id),
        }

    def _require_active_holder(
        self, conn: sqlite3.Connection, holder_id: str, role: str = "参与人"
    ) -> sqlite3.Row:
        row = self._holder_by_id(conn, holder_id)
        if row is None:
            raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {holder_id} 不存在")
        if row["status"] == HOLDER_MERGED:
            current = self._account_id(conn, holder_id)
            raise ApiError(
                409,
                "HOLDER_MERGED",
                f"{role} {holder_id} 已因合档停用，不能作为新业务的{role}；"
                f"请使用保留账户 {current}",
                extra={
                    "merged_holder_id": holder_id,
                    "merged_into": row["merged_into"],
                    "current_account_id": current,
                },
            )
        return row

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
        """Invalidate every open proposal whose holders no longer match reality.

        A proposal also stops being viable the moment one of its listed
        profiles is merged away: the merged profile may not take part in new
        business, so the whole cycle is closed and its reservations released.
        """
        open_ids = conn.execute(
            "SELECT id FROM proposals WHERE status = 'open' ORDER BY created_at"
        ).fetchall()
        invalidated: list[str] = []
        for pid_row in open_ids:
            pid = pid_row["id"]
            parts = self._participants(conn, pid)
            mismatches = []
            for part in parts:
                profile = self._holder_by_id(conn, part["holder_id"])
                item = self._collectible(conn, part["item_id"])
                if profile is not None and profile["status"] == HOLDER_MERGED:
                    mismatches.append(
                        {
                            "holder_id": part["holder_id"],
                            "item_id": part["item_id"],
                            "expected_holder": part["holder_id"],
                            "actual_holder": self._account_id(conn, part["holder_id"]),
                            "reason": REASON_HOLDER_MERGED,
                            "caused_by_proposal": None,
                        }
                    )
                elif item is None or self._account_id(conn, item["holder_id"]) != (
                    self._account_id(conn, part["holder_id"])
                ):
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
                            "actual_holder": (
                                None
                                if item is None
                                else self._account_id(conn, item["holder_id"])
                            ),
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
            merged_only = all(
                m.get("reason") == REASON_HOLDER_MERGED for m in mismatches
            )
            item_name = None
            item_row = self._collectible(conn, first["item_id"])
            if item_row is not None:
                item_name = item_row["name"]
            if merged_only:
                message = (
                    f"参与者账户 {first['expected_holder']} 已因合档停用，"
                    "不能再作为提案参与人"
                )
                reason_code = REASON_HOLDER_MERGED
            else:
                message = (
                    f"原持有人已不再持有物品 {first['item_id']}"
                    f"（{item_name}）：列出持有人 {first['expected_holder']}，"
                    f"现持有人 {first['actual_holder']}"
                )
                reason_code = "HOLDER_MISMATCH"
            if cause_pid:
                message += f"，由提案 {cause_pid} 的交割导致"
            self._close(
                conn,
                proposal,
                INVALIDATED,
                reason_code,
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
                code=reason_code,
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
        points_swept = self._sweep_points(conn, now)
        return {
            "expired": expired,
            "invalidated": invalidated,
            **loans_swept,
            **points_swept,
        }

    # -- serialisation / presentation -------------------------------------- #

    def _item_view(self, conn: sqlite3.Connection, item: sqlite3.Row, now: float) -> dict:
        owner_id = self._account_id(conn, item["holder_id"])
        holder = self._holder_by_id(conn, owner_id)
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
                # Historical party ids are never rewritten; the account ids
                # show who is effective today (after any merge).
                "from_holder": last_transfer["from_holder"],
                "to_holder": last_transfer["to_holder"],
                "from_account_id": self._account_id(conn, last_transfer["from_holder"]),
                "to_account_id": self._account_id(conn, last_transfer["to_holder"]),
                "at": iso(last_transfer["at"]),
                "reason": {
                    "status": prop["status"] if prop else None,
                    "code": prop["reason_code"] if prop else None,
                    "message": prop["reason"] if prop else None,
                },
            }

        # Touring-loan summary.  ``holder`` stays the *owner*; custodian tells
        # who physically holds the item while it is on loan.  Both ids resolve
        # through any merge so an old profile id always names today's account.
        active_loans = self._active_loans(conn, item["id"])
        latest_loan = active_loans[-1] if active_loans else None
        custodian_id = (
            self._account_id(conn, latest_loan["borrower_id"])
            if latest_loan is not None
            else owner_id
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
            "holder": {"id": owner_id, "name": holder["name"] if holder else None},
            "owner": {"id": owner_id, "name": holder["name"] if holder else None},
            # The stored profile (may be a merged-away id); ``owner``/``holder``
            # above always name the account that is effective today.
            "owner_profile_id": item["holder_id"],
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
                    "current_account_id": self._account_id(conn, part["holder_id"]),
                    "gives_item_id": part["item_id"],
                    "gives_item_name": item["name"] if item else None,
                    "receives_item_id": receiving_item,
                    "receives_item_name": receiving_name,
                    "receives_from_holder": parts[(idx + 1) % n]["holder_id"],
                    "confirmed_at": iso(c["confirmed_at"]) if c else None,
                    "confirmation_active": bool(c and c["released_at"] is None),
                    "released_at": iso(c["released_at"]) if c and c["released_at"] else None,
                    "item_reserved_here": part["item_id"] in reserved,
                    "item_still_held": bool(
                        item and self._account_id(conn, item["holder_id"])
                        == self._account_id(conn, part["holder_id"])
                    ),
                }
            )

        final_holders = []
        for part in parts:
            item = self._collectible(conn, part["item_id"])
            holder_id = None if item is None else self._account_id(conn, item["holder_id"])
            holder_name = None
            if holder_id is not None:
                row = self._holder_by_id(conn, holder_id)
                holder_name = row["name"] if row else None
            final_holders.append(
                {
                    "item_id": part["item_id"],
                    "holder_id": holder_id,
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
                "guarantee_points": {
                    "trustees": conn.execute(
                        "SELECT COUNT(*) AS c FROM trustees"
                    ).fetchone()["c"],
                    "escrows_frozen": conn.execute(
                        "SELECT COUNT(*) AS c FROM point_escrows WHERE status = ?",
                        (ESCROW_FROZEN,),
                    ).fetchone()["c"],
                    "escrows_released": conn.execute(
                        "SELECT COUNT(*) AS c FROM point_escrows WHERE status = ?",
                        (ESCROW_RELEASED,),
                    ).fetchone()["c"],
                    "escrows_resolved": conn.execute(
                        "SELECT COUNT(*) AS c FROM point_escrows WHERE status = ?",
                        (ESCROW_RESOLVED,),
                    ).fetchone()["c"],
                    "claims_open": conn.execute(
                        "SELECT COUNT(*) AS c FROM loan_claims WHERE status = ?",
                        (CLAIM_OPEN,),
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
            now = self._now()
            self._sweep(conn, now)
            rows = conn.execute(
                "SELECT * FROM holders ORDER BY created_at, id"
            ).fetchall()
            out = []
            for r in rows:
                current = self._account_id(conn, r["id"])
                out.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "status": r["status"],
                        "merged_into": r["merged_into"],
                        "current_account_id": current,
                        "merged_at": iso(r["merged_at"]),
                        "created_at": iso(r["created_at"]),
                    }
                )
            return out

    def get_holder(self, holder_id: str) -> dict:
        """Profile view that resolves an old merged id to today's account."""
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            row = self._holder_by_id(conn, holder_id)
            if row is None:
                raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {holder_id} 不存在")
            chain = []
            seen: set[str] = set()
            cursor = holder_id
            while cursor is not None and cursor not in seen:
                seen.add(cursor)
                node = self._holder_by_id(conn, cursor)
                if node is None:
                    break
                chain.append(
                    {
                        "id": node["id"],
                        "name": node["name"],
                        "status": node["status"],
                        "merged_into": node["merged_into"],
                        "at": iso(node["merged_at"]),
                    }
                )
                cursor = node["merged_into"]
            current = self._account_id(conn, holder_id)
            merges = conn.execute(
                "SELECT * FROM holder_merges WHERE keep_holder_id = ? "
                "OR merged_holder_id = ? ORDER BY merged_at, id",
                (holder_id, holder_id),
            ).fetchall()
            return {
                "id": row["id"],
                "name": row["name"],
                "status": row["status"],
                "created_at": iso(row["created_at"]),
                "merged_at": iso(row["merged_at"]),
                "merged_into": row["merged_into"],
                "current_account_id": current,
                "resolution_chain": chain,
                "merges": [
                    {
                        "id": m["id"],
                        "keep_holder_id": m["keep_holder_id"],
                        "merged_holder_id": m["merged_holder_id"],
                        "merged_at": iso(m["merged_at"]),
                    }
                    for m in merges
                ],
            }

    # -- duplicate-profile merging ----------------------------------------- #
    #
    # A member who registered two accounts can prove control of both tokens
    # and ask to fold one profile into the other.  The merge is one SQLite
    # transaction, so it linearises against settlements, handoffs and other
    # merges: every competing request observes a complete before or after
    # state.  The merged-away profile keeps its id for history, but its token
    # stops authenticating and it can never again be named in new business.
    # Ownership, custody and every outstanding loan segment are re-pointed
    # only through *resolution* (``merged_into`` chains), never rewritten, so
    # historical participant ids stay as they were while current rights follow
    # the surviving account.
    # ------------------------------------------------------------------ #

    def _close_open_proposals_with_holder(
        self, conn: sqlite3.Connection, holder_id: str, now: float
    ) -> list[dict]:
        affected = conn.execute(
            "SELECT p.* FROM proposals p JOIN participants pa ON pa.proposal_id = p.id "
            "WHERE p.status = 'open' AND pa.holder_id = ? ORDER BY p.created_at, p.id",
            (holder_id,),
        ).fetchall()
        closed = []
        for proposal in affected:
            self._close(
                conn,
                proposal,
                INVALIDATED,
                "HOLDER_MERGED",
                f"提案包含已因合档停用的账户 {holder_id}，整案作废并解除全部占用",
                now,
            )
            released = self._release_all_confirmations(
                conn, proposal["id"], now, "HOLDER_MERGED"
            )
            self._log(
                conn,
                now,
                "INVALIDATED",
                proposal_id=proposal["id"],
                code="HOLDER_MERGED",
                merged_holder_id=holder_id,
                released=released,
            )
            closed.append(proposal["id"])
        return closed

    def _void_merge_affected_requests(
        self, conn: sqlite3.Connection, merged_id: str, now: float
    ) -> tuple[list[dict], list[dict]]:
        """Void unaccepted handoffs issued by or addressed to the merged account."""
        offers = []
        for offer in conn.execute(
            "SELECT * FROM loan_offers WHERE status = 'pending' "
            "AND (from_holder_id = ? OR to_holder_id = ?) ORDER BY created_at, id",
            (merged_id, merged_id),
        ).fetchall():
            self._void_offer(conn, offer, now, REASON_HOLDER_MERGED)
            offers.append(offer["id"])
        requests = []
        for req in conn.execute(
            "SELECT * FROM loan_return_requests WHERE status = 'pending' "
            "AND (requested_by = ? OR to_holder_id = ?) ORDER BY created_at, id",
            (merged_id, merged_id),
        ).fetchall():
            self._void_return_request(
                conn, req, now, REASON_HOLDER_MERGED
            )
            requests.append(req["id"])
        return offers, requests

    def _void_offers_with_borrower_in_chain(
        self, conn: sqlite3.Connection, keep_id: str, merged_id: str, now: float
    ) -> list[dict]:
        """Void pending handoffs made impossible by the merge.

        After the merge the surviving account may already owe an item in some
        chain.  A still-pending handoff addressed to that account (either under
        the kept id or the just-merged profile id) can never be accepted, since
        that would lend to the same borrower twice.  It is voided immediately.
        Offers addressed to other members are left untouched: a valid request
        must not be cancelled merely because a merge happened.
        """
        voided = []
        pending = conn.execute(
            "SELECT * FROM loan_offers WHERE status = 'pending' "
            "AND to_holder_id IN (?, ?) ORDER BY created_at, id",
            (keep_id, merged_id),
        ).fetchall()
        for offer in pending:
            if self._account_id(conn, offer["to_holder_id"]) != keep_id:
                continue
            active = self._active_loans(conn, offer["item_id"])
            borrowers = {self._account_id(conn, l["borrower_id"]) for l in active}
            if keep_id in borrowers:
                self._void_offer(conn, offer, now, REASON_BORROWER_IN_CHAIN)
                voided.append(offer["id"])
        return voided

    def merge_holders(
        self,
        keep_token: str,
        merge_token: str,
        keep_holder_id: str,
        merge_holder_id: str,
    ) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)

            keep = self._raw_holder_by_token(conn, keep_token)
            other = self._raw_holder_by_token(conn, merge_token)
            if keep["id"] != keep_holder_id or other["id"] != merge_holder_id:
                raise ApiError(
                    403,
                    "MERGE_TOKEN_MISMATCH",
                    "提供的令牌与要合并的两个账户编号不一致",
                )
            if keep["id"] == other["id"]:
                raise ApiError(
                    422, "MERGE_SAME_HOLDER", "不能把一个账户合并到它自己"
                )
            for role, row in (("保留", keep), ("被停用", other)):
                if row["status"] == HOLDER_MERGED:
                    raise ApiError(
                        409,
                        "HOLDER_ALREADY_MERGED",
                        f"{role}账户 {row['id']} 已经因合档停用，不能再次参与合档",
                        extra={
                            "holder_id": row["id"],
                            "merged_into": row["merged_into"],
                            "current_account_id": self._account_id(conn, row["id"]),
                        },
                    )

            keep_id = keep["id"]
            merged_id = other["id"]

            # 1. Finish (void) every unaccepted handoff issued by / addressed to
            #    the account that is about to disappear.
            voided_offers, voided_returns = self._void_merge_affected_requests(
                conn, merged_id, now
            )

            # 2. Every open exchange proposal that includes the profile is
            #    invalidated and its reservations released at once, freeing
            #    the other participants' items for reuse.
            closed_proposals = self._close_open_proposals_with_holder(
                conn, merged_id, now
            )

            # 3. Move ownership of the profile's items to the surviving
            #    account.  This is a book-keeping identity change, not a swap
            #    settlement: no ``transfers`` row, no physical handoff.
            moved_items = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM collectibles WHERE holder_id = ? ORDER BY id",
                    (merged_id,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE collectibles SET holder_id = ? WHERE holder_id = ?",
                (keep_id, merged_id),
            )

            # 4. Mark the profile merged.  ``merged_holder_id`` is UNIQUE, so a
            #    concurrent second merge of the same profile fails loudly.
            conn.execute(
                "UPDATE holders SET status = 'merged', merged_into = ?, merged_at = ? "
                "WHERE id = ? AND status = 'active'",
                (keep_id, now, merged_id),
            )
            merge_id = "M-" + uuid.uuid4().hex[:12]
            details = {
                "moved_items": moved_items,
                "closed_proposals": closed_proposals,
                "voided_offers": voided_offers,
                "voided_return_requests": voided_returns,
            }
            try:
                conn.execute(
                    "INSERT INTO holder_merges (id, keep_holder_id, merged_holder_id, "
                    "merged_at, actor, details) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        merge_id, keep_id, merged_id, now, keep_id,
                        json.dumps(details, ensure_ascii=False, sort_keys=True),
                    ),
                )
            except sqlite3.IntegrityError as exc:  # pragma: no cover - guarded above
                raise ApiError(409, "HOLDER_ALREADY_MERGED", "该账户已被合并") from exc

            # 5. Lending offers that are unrelated to the profile can survive,
            #    unless the merge made the recipient an existing unreturned
            #    borrower in the same chain.
            borrower_voided = self._void_offers_with_borrower_in_chain(
                conn, keep_id, merged_id, now
            )
            details["borrower_in_chain_voided"] = borrower_voided

            self._log(
                conn,
                now,
                "HOLDER_MERGED",
                actor=keep_id,
                merge=merge_id,
                keep_holder_id=keep_id,
                merged_holder_id=merged_id,
                **details,
            )
            return {
                "merge_id": merge_id,
                "at": iso(now),
                "kept": {"id": keep_id, "name": keep["name"]},
                "merged": {
                    "id": merged_id,
                    "name": other["name"],
                    "token_disabled": True,
                },
                "current_account_id": keep_id,
                "moved_items": moved_items,
                "closed_proposals": closed_proposals,
                "voided_offers": voided_offers + borrower_voided,
                "voided_return_requests": voided_returns,
                "details": details,
            }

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
                        "from_account_id": self._account_id(conn, t["from_holder"]),
                        "to_account_id": self._account_id(conn, t["to_holder"]),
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
                "current_holder": self._account_id(conn, item["holder_id"]),
                "owner_profile_id": item["holder_id"],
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
            # listed holder.  This is re-checked on every confirmation.  A
            # merged-away profile can no longer be named in a new cycle.
            seen_accounts = set()
            for entry in cycle:
                holder = self._holder_by_id(conn, entry["holder_id"])
                if holder is None:
                    raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {entry['holder_id']} 不存在")
                if holder["status"] == HOLDER_MERGED:
                    self._require_active_holder(conn, entry["holder_id"], "参与人")
                account_id = self._account_id(conn, entry["holder_id"])
                if account_id in seen_accounts:
                    raise ApiError(
                        422,
                        "DUPLICATE_HOLDER",
                        f"持有人 {entry['holder_id']} 与同一账户的其他参与者重复"
                        "（合档后按同一账户计）",
                    )
                seen_accounts.add(account_id)
                item = self._collectible(conn, entry["item_id"])
                if item is None:
                    raise ApiError(
                        404, "COLLECTIBLE_NOT_FOUND", f"收藏品 {entry['item_id']} 不存在"
                    )
                if self._account_id(conn, item["holder_id"]) != account_id:
                    raise ApiError(
                        409,
                        "NOT_CURRENT_HOLDER",
                        f"收藏品 {entry['item_id']} 当前持有人为 "
                        f"{self._account_id(conn, item['holder_id'])}，"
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
            if item is None or self._account_id(conn, item["holder_id"]) != self._account_id(
                conn, holder["id"]
            ):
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
                if other_item is None or self._account_id(
                    conn, other_item["holder_id"]
                ) != self._account_id(conn, other["holder_id"]):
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
        # Identity is resolved through merges; a merged-away profile can never
        # be a participant of a live cycle.
        for part in parts:
            if self._holder_by_id(conn, part["holder_id"])["status"] == HOLDER_MERGED:
                raise ApiError(
                    409,
                    "CYCLE_STALE",
                    "交割前复核失败：参与者账户已因合档停用",
                )
            item = self._collectible(conn, part["item_id"])
            if item is None or self._account_id(
                conn, item["holder_id"]
            ) != self._account_id(conn, part["holder_id"]):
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
            if not require_confirmed and part is None:
                raise ApiError(
                    403, "NOT_PARTICIPANT", "只有方案内的参与者可以拒绝或撤回"
                )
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
        if latest is not None:
            return self._account_id(conn, latest["borrower_id"])
        return self._account_id(conn, item["holder_id"])

    def _is_root(self, loan: sqlite3.Row) -> bool:
        return loan["parent_loan_id"] is None

    def _is_merged(self, conn: sqlite3.Connection, holder_id: str | None) -> bool:
        return holder_id is not None and self._account_id(conn, holder_id) != holder_id

    def _segment_same_account(
        self, conn: sqlite3.Connection, item: sqlite3.Row, loan: sqlite3.Row
    ) -> tuple[bool, bool]:
        """Whether both sides of a segment are one account, and if a merge did it.

        Returns ``(same_account, merge_involved)``.  ``merge_involved`` is true
        when at least one snapshot party resolves to a different (surviving)
        account, i.e. the coincidence is *caused by* a merge rather than merely
        by an ownership change that made the borrower the current owner.
        """
        borrower_account = self._account_id(conn, loan["borrower_id"])
        receiver = self._return_receiver_id(conn, item, loan)
        if borrower_account is None or borrower_account != receiver:
            return False, False
        merge_involved = (
            self._is_merged(conn, loan["borrower_id"])
            or self._is_merged(conn, loan["lender_id"])
            or (self._is_root(loan) and self._is_merged(conn, item["holder_id"]))
        )
        return True, merge_involved

    def _return_receiver_id(
        self, conn: sqlite3.Connection, item: sqlite3.Row, loan: sqlite3.Row
    ) -> str:
        """Who may accept the return of this segment.

        For re-loans it is always the snapshot lender (the previous custodian).
        For the root loan recall and return-receive rights follow ownership:
        whoever currently owns the item receives the final return.  Snapshots
        resolve through merges, so the account that is effective today acts.
        """
        if self._is_root(loan):
            return self._account_id(conn, item["holder_id"])
        return self._account_id(conn, loan["lender_id"])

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
        # Historical party names stay as they were; account ids/names show who
        # may act today after any merge.
        to = self._holder_by_id(conn, offer["to_holder_id"])
        frm = self._holder_by_id(conn, offer["from_holder_id"])
        to_account = self._account(conn, offer["to_holder_id"])
        from_account = self._account(conn, offer["from_holder_id"])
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
            "from_account": {
                "id": self._account_id(conn, offer["from_holder_id"]),
                "name": from_account["name"] if from_account else None,
            },
            "to_account": {
                "id": self._account_id(conn, offer["to_holder_id"]),
                "name": to_account["name"] if to_account else None,
            },
            "from_account_id": self._account_id(conn, offer["from_holder_id"]),
            "to_account_id": self._account_id(conn, offer["to_holder_id"]),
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
            "guarantee_amount": int(offer["guarantee_amount"] or 0),
            "parent_due_at": iso(parent["due_at"]) if parent else None,
        }

    def _loan_view(self, conn: sqlite3.Connection, item: sqlite3.Row, loan: sqlite3.Row, now: float) -> dict:
        # Snapshot names as recorded; account fields resolve through merges.
        lender = self._holder_by_id(conn, loan["lender_id"])
        borrower = self._holder_by_id(conn, loan["borrower_id"])
        lender_account = self._account(conn, loan["lender_id"])
        borrower_account_row = self._account(conn, loan["borrower_id"])
        receiver_id = self._return_receiver_id(conn, item, loan)
        receiver = self._holder_by_id(conn, receiver_id)
        active = self._active_loans(conn, loan["item_id"])
        frozen = self._chain_is_frozen(conn, active, now)
        overdue = now >= loan["due_at"]
        custodian_id = self._custodian_id(conn, item)
        borrower_account = self._account_id(conn, loan["borrower_id"])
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
            # Snapshot parties as recorded at handoff time ...
            "lender": {"id": loan["lender_id"], "name": lender["name"] if lender else None},
            "borrower": {"id": loan["borrower_id"], "name": borrower["name"] if borrower else None},
            "lender_account": {
                "id": self._account_id(conn, loan["lender_id"]),
                "name": lender_account["name"] if lender_account else None,
            },
            "borrower_account": {
                "id": borrower_account,
                "name": borrower_account_row["name"] if borrower_account_row else None,
            },
            "lender_account_id": self._account_id(conn, loan["lender_id"]),
            "borrower_account_id": borrower_account,
            "created_at": iso(loan["created_at"]),
            "due_at": iso(loan["due_at"]),
            "overdue": overdue,
            "recalled_at": iso(loan["recalled_at"]),
            "recalled": loan["recalled_at"] is not None,
            "returned_at": iso(loan["returned_at"]),
            "return_kind": loan["return_kind"],
            "status": "returned" if loan["returned_at"] is not None else "active",
            "frozen": frozen and loan["returned_at"] is None,
            # Guarantee points negotiated for this segment (zero when none).
            # The full escrow state (window, parties, claim, settlement) is
            # exposed through GET /loans/{id}/guarantee to authorised members.
            "guarantee_amount": int(loan["guarantee_amount"] or 0),
            # ... and who may act on it now.
            "current_borrower_id": borrower_account if loan["returned_at"] is None else None,
            "return_receiver": {
                "id": receiver_id,
                "name": receiver["name"] if receiver else None,
            },
            "return_receiver_follows_ownership": self._is_root(loan),
            # True when a merge put both sides of this segment in one account:
            # the segment is closed by that account, not by a physical handoff.
            "same_account_after_merge": (
                loan["returned_at"] is None
                and self._segment_same_account(conn, item, loan)
                == (True, True)
            ),
            "is_current_custodian_segment": (
                loan["returned_at"] is None and borrower_account == custodian_id
            ),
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
        active = self._active_loans(conn, item_id)
        latest = active[-1] if active else None
        custodian_id = self._custodian_id(conn, item)
        owner_id = self._account_id(conn, item["holder_id"])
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
            same_account, merge_involved = self._segment_same_account(
                conn, item, latest
            )
            # Only a merge-induced coincidence is a same-account closing; an
            # ordinary ownership move that happens to make the borrower the
            # owner is still a physical return.
            same_account_after_merge = same_account and merge_involved
            if same_account_after_merge:
                instruction = (
                    "合档后本段还物双方属于同一账户：轮到该段时可由该账户直接结清，"
                    "记录为同账户结清而非实物交接"
                )
            elif pending_req is not None:
                instruction = "还物请求已发出，等待接收方本人接收"
            else:
                instruction = "实际保管人应发起还物，交给该接收方并由其本人接收"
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
                "same_account": same_account,
                "same_account_after_merge": same_account_after_merge,
                "return_request_id": pending_req["id"] if pending_req else None,
                "return_request_pending": pending_req is not None,
                "instruction": instruction,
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
                "to_account_id": self._account_id(conn, r["to_holder_id"]),
                "requested_by": r["requested_by"],
                "requested_by_account_id": self._account_id(conn, r["requested_by"]),
                "status": r["status"],
                "created_at": iso(r["created_at"]),
                "completed_at": iso(r["completed_at"]),
                "completion_kind": r["completion_kind"],
                "void_reason": r["void_reason"],
            }
            for r in conn.execute(
                "SELECT * FROM loan_return_requests WHERE item_id = ? ORDER BY created_at, id",
                (item_id,),
            ).fetchall()
        ]
        owner = self._holder_by_id(conn, owner_id)
        custodian = self._holder_by_id(conn, custodian_id)
        return {
            "item_id": item_id,
            "on_loan": bool(active),
            "owner": {"id": owner_id, "name": owner["name"] if owner else None},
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
        guarantee_amount: int = 0,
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
            if target["status"] == HOLDER_MERGED:
                self._require_active_holder(conn, to_holder_id, "接收人")
            if target["id"] == actor["id"]:
                raise ApiError(422, "CANNOT_LEND_TO_SELF", "不能向自己发起借出或转借")
            if not isinstance(guarantee_amount, int) or isinstance(guarantee_amount, bool):
                raise ApiError(
                    422, "INVALID_GUARANTEE_AMOUNT",
                    "担保额必须是零或正整数积分",
                )
            if guarantee_amount < 0:
                raise ApiError(
                    422, "INVALID_GUARANTEE_AMOUNT",
                    "担保额不能为负；缺省为零",
                )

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
            # Identity is resolved through merges: two profiles merged into one
            # account count as the same member.
            target_account = self._account_id(conn, target["id"])
            chain_borrowers = {
                self._account_id(conn, l["borrower_id"]) for l in active
            }
            if target_account in chain_borrowers:
                raise ApiError(
                    409,
                    "BORROWER_ALREADY_IN_CHAIN",
                    "该成员（含合档后的同一账户）已经在尚未归还的借展链中担任过借方，"
                    "不能再次成为借方",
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
                "parent_loan_id, custody_loan_id, status, created_at, expires_at, "
                "guarantee_amount) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    offer_id, item_id, actor["id"], target["id"],
                    parent["id"] if parent is not None else None,
                    custody_loan_id, now, deadline, int(guarantee_amount),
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
                guarantee_amount=int(guarantee_amount),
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

            chain_borrowers = {
                self._account_id(conn, l["borrower_id"]) for l in active
            }
            if self._account_id(conn, holder["id"]) in chain_borrowers:
                self._void_offer(
                    conn, offer, now, REASON_BORROWER_IN_CHAIN, actor=holder["id"]
                )
                raise ApiError(
                    409,
                    "BORROWER_ALREADY_IN_CHAIN",
                    "该成员（含合档后的同一账户）已经在尚未归还的借展链中担任过借方",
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
            guarantee_amount = int(offer["guarantee_amount"] or 0)
            # Freeze the agreed guarantee out of the *borrower's* (the accepting
            # holder's) available points.  A shortage aborts the whole handoff:
            # the offer stays pending and can be accepted again once the member
            # has enough points.  All of this is one transaction, so a balance
            # can never change without the handoff also succeeding (or vice
            # versa).
            if guarantee_amount > 0:
                available = self._available_points(conn, holder["id"])
                if available < guarantee_amount:
                    raise ApiError(
                        409,
                        "INSUFFICIENT_POINTS",
                        "可用积分不足，无法冻结本邀约约定的担保额；"
                        "邀约仍有效，积分充足后可再接收",
                        extra={
                            "offer_id": offer["id"],
                            "guarantee_amount": guarantee_amount,
                            "available_points": available,
                            "shortfall": guarantee_amount - available,
                        },
                    )
            try:
                conn.execute(
                    "INSERT INTO loans (id, item_id, seq, parent_loan_id, lender_id, "
                    "borrower_id, created_at, due_at, custody_loan_id, guarantee_amount) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        loan_id, item["id"], next_seq,
                        parent["id"] if parent is not None else None,
                        custodian_id, holder["id"], now, offer["expires_at"],
                        parent["id"] if parent is not None else None,
                        guarantee_amount,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(
                    409, "HANDOFF_ALREADY_COMPLETED",
                    "本段保管期已有一次交接成功，不能再次交接",
                ) from exc

            if guarantee_amount > 0:
                escrow_id = "E-" + uuid.uuid4().hex[:12]
                conn.execute(
                    "INSERT INTO point_escrows (id, loan_id, item_id, amount, "
                    "borrower_id, status, frozen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        escrow_id, loan_id, item["id"], guarantee_amount,
                        holder["id"], ESCROW_FROZEN, now,
                    ),
                )
                self._ledger(
                    conn, now, holder["id"], LEDGER_FREEZE, guarantee_amount,
                    ref_kind="escrow", ref_id=escrow_id,
                    detail={
                        "loan_id": loan_id, "offer_id": offer["id"],
                        "item_id": item["id"],
                    },
                )
                self._log(
                    conn, now, "GUARANTEE_FROZEN",
                    actor=holder["id"], escrow=escrow_id, loan=loan_id,
                    item=item["id"], amount=guarantee_amount,
                )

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
                conn, now, "LOAN_HANDOFF_ACCEPTED",
                actor=holder["id"], item=item["id"], offer=offer_id, loan=loan_id,
                offer_kind="reloan" if parent is not None else "loan",
                from_holder=custodian_id, to_holder=holder["id"],
                due_at=iso(offer["expires_at"]),
                guarantee_amount=guarantee_amount,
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
                # Root recall rights follow current ownership (through merges).
                if holder["id"] != self._account_id(conn, item["holder_id"]):
                    raise ApiError(
                        403, "NOT_RECALL_AUTHORIZED",
                        "只有藏品当前所有人能召回最初一笔借出（权利随所有权移交）",
                    )
            elif holder["id"] != self._account_id(conn, loan["lender_id"]):
                raise ApiError(
                    403,
                    "NOT_RECALL_AUTHORIZED",
                    "只有该笔借出的出借方本人（或其合档后的账户）可以召回",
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
                    "只有实际保管人（或其合档后的账户）可以发起还物",
                )

            receiver_id = self._return_receiver_id(conn, item, loan)
            same_account = receiver_id == custodian_id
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
                same_account_after_merge=same_account,
            )
            return {
                "id": req_id,
                "loan_id": loan_id,
                "item_id": item["id"],
                "to_holder_id": receiver_id,
                "requested_by": holder["id"],
                "status": RETURN_PENDING,
                "same_account": same_account,
                "same_account_after_merge": same_account and self._is_merged(
                    conn, loan["borrower_id"]
                ),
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

            # A merge can put both sides of this segment in one account.  Then
            # closing it is a same-account settlement, not a physical handoff:
            # the account closes exactly this segment when its turn comes and
            # no item crosses between accounts.  Never crosses segments.
            completion_kind = (
                COMPLETION_SAME_ACCOUNT
                if self._segment_same_account(conn, item, loan) == (True, True)
                else COMPLETION_HANDOFF
            )
            same_account = completion_kind == COMPLETION_SAME_ACCOUNT
            conn.execute(
                "UPDATE loans SET returned_at = ?, return_kind = ? WHERE id = ?",
                (now, completion_kind, loan["id"]),
            )
            conn.execute(
                "UPDATE loan_return_requests SET status = 'completed', completed_at = ?, "
                "completion_kind = ? WHERE id = ?",
                (now, completion_kind, request_id),
            )
            # Guarantee handling for this segment.
            # * A physical return opens a 48h claim window for the receiver who
            #   just accepted the item; the freeze stays until the window lapses
            #   or a trustee settles a claim.
            # * A same-account settlement is not a physical handoff: the full
            #   guarantee goes straight back and no claim window exists.
            escrow = self._escrow_for_loan(conn, loan["id"])
            if escrow is not None:
                if same_account:
                    self._release_escrow(
                        conn, escrow, now, RELEASE_SAME_ACCOUNT,
                        receiver_id=receiver_id,
                    )
                else:
                    deadline = now + CLAIM_WINDOW_SECONDS
                    conn.execute(
                        "UPDATE point_escrows SET returned_at = ?, claim_deadline = ?, "
                        "return_receiver_id = ? WHERE id = ?",
                        (now, deadline, receiver_id, escrow["id"]),
                    )
                    self._log(
                        conn, now, "GUARANTEE_WINDOW_OPENED",
                        actor=holder["id"], escrow=escrow["id"], loan=loan["id"],
                        item=item["id"], return_receiver=receiver_id,
                        claim_deadline=iso(deadline),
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
                to_holder=receiver_id, completion_kind=completion_kind,
                same_account_after_merge=same_account,
                guarantee_amount=int(loan["guarantee_amount"] or 0),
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

    # ------------------------------------------------------------------ #
    # Guarantee points (担保积分)
    #
    # Points are internal, group-only scrip.  Trustees grant points with an
    # idempotent reference; accepting a loan offer freezes the agreed
    # guarantee out of the borrower's available balance.  After a physical
    # return the receiver has 48 hours to file one damage claim; an unclaimed
    # escrow is released by the deterministic sweep, a claimed one stays
    # frozen until a trustee approves or rejects it.  Every movement is an
    # append-only ``point_ledger`` row, and unique indexes make double
    # freezes, payouts or refunds impossible even under races.
    # ------------------------------------------------------------------ #

    def _trustee_by_token(self, conn: sqlite3.Connection, token: str | None) -> sqlite3.Row:
        if not token:
            raise ApiError(
                401, "MISSING_TRUSTEE_TOKEN",
                "该操作需要理事令牌 X-Trustee-Token（与会员令牌相互独立）",
            )
        row = conn.execute(
            "SELECT * FROM trustees WHERE token = ?", (token,)
        ).fetchone()
        if row is None:
            raise ApiError(401, "INVALID_TRUSTEE_TOKEN", "理事令牌无效")
        return row

    def _ledger(
        self,
        conn: sqlite3.Connection,
        now: float,
        account_id: str,
        kind: str,
        amount: int,
        ref_kind: str | None = None,
        ref_id: str | None = None,
        detail: dict | None = None,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO point_ledger (at, account_id, kind, amount, ref_kind, ref_id, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                now, account_id, kind, int(amount), ref_kind, ref_id,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
            ),
        )
        return int(cur.lastrowid)

    _LEDGER_SIGN = {
        LEDGER_GRANT: 1,
        LEDGER_FREEZE: -1,
        LEDGER_RELEASE: 1,
        LEDGER_PAYOUT: 1,
        LEDGER_REFUND: 1,
    }

    def _available_points(self, conn: sqlite3.Connection, holder_id: str) -> int:
        """Available balance of the effective account (frozen amounts excluded).

        Ledger rows are never rewritten by a merge: entries written against a
        profile that has since been merged away are folded in here by resolving
        every stored account through the merge chain.  The resolution is
        memoised per transaction so the fold stays linear in the ledger size.
        """
        account_id = self._account_id(conn, holder_id)
        if account_id is None:
            return 0
        cache: dict[str, str] = {}

        def resolve(hid: str) -> str:
            if hid not in cache:
                cache[hid] = self._account_id(conn, hid)
            return cache[hid]

        total = 0
        for r in conn.execute(
            "SELECT account_id, kind, amount FROM point_ledger"
        ).fetchall():
            if resolve(r["account_id"]) != account_id:
                continue
            total += self._LEDGER_SIGN[r["kind"]] * int(r["amount"])
        return total

    def _frozen_points(self, conn: sqlite3.Connection, holder_id: str) -> int:
        account_id = self._account_id(conn, holder_id)
        if account_id is None:
            return 0
        total = 0
        for e in conn.execute(
            "SELECT * FROM point_escrows WHERE status = ?", (ESCROW_FROZEN,)
        ).fetchall():
            if self._account_id(conn, e["borrower_id"]) == account_id:
                total += int(e["amount"])
        return total

    def _escrow_for_loan(
        self, conn: sqlite3.Connection, loan_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM point_escrows WHERE loan_id = ?", (loan_id,)
        ).fetchone()

    def _claim_for_escrow(
        self, conn: sqlite3.Connection, escrow_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM loan_claims WHERE escrow_id = ?", (escrow_id,)
        ).fetchone()

    def _release_escrow(
        self,
        conn: sqlite3.Connection,
        escrow: sqlite3.Row,
        now: float,
        reason: str,
        receiver_id: str | None = None,
    ) -> None:
        """Return a full escrow to the borrower's current account.

        The guarded UPDATE plus the per-escrow unique ledger index make this
        safe under any interleaving: the first caller releases, every later
        caller finds the row already terminal.
        """
        cur = conn.execute(
            "UPDATE point_escrows SET status = ?, released_at = ?, release_reason = ? "
            "WHERE id = ? AND status = ?",
            (ESCROW_RELEASED, now, reason, escrow["id"], ESCROW_FROZEN),
        )
        if cur.rowcount == 0:
            return
        borrower_account = self._account_id(conn, escrow["borrower_id"])
        self._ledger(
            conn, now, borrower_account, LEDGER_RELEASE, int(escrow["amount"]),
            ref_kind="escrow", ref_id=escrow["id"],
            detail={"loan_id": escrow["loan_id"], "reason": reason},
        )
        self._log(
            conn, now, "GUARANTEE_RELEASED",
            escrow=escrow["id"], loan=escrow["loan_id"], item=escrow["item_id"],
            amount=int(escrow["amount"]), reason=reason,
            borrower_account=borrower_account,
            return_receiver=receiver_id,
        )

    def _sweep_points(self, conn: sqlite3.Connection, now: float) -> dict:
        """Release escrows whose 48h claim window lapsed without a claim.

        Deterministic and idempotent, and run inside every request
        transaction: even if the service was down across the deadline, the
        next query or point movement observes the correct balances.
        """
        released = []
        rows = conn.execute(
            "SELECT * FROM point_escrows WHERE status = ? AND claim_deadline IS NOT NULL "
            "AND claim_deadline <= ? ORDER BY claim_deadline, id",
            (ESCROW_FROZEN, now),
        ).fetchall()
        for escrow in rows:
            if self._claim_for_escrow(conn, escrow["id"]) is not None:
                # A claim was filed in time: the freeze waits for a trustee.
                continue
            self._release_escrow(
                conn, escrow, now, RELEASE_NO_CLAIM,
                receiver_id=escrow["return_receiver_id"],
            )
            released.append(escrow["id"])
        return {"guarantees_released": released}

    # -- presentation ------------------------------------------------------- #

    def _claim_view(self, conn: sqlite3.Connection, claim: sqlite3.Row, now: float) -> dict:
        claimant = self._holder_by_id(conn, claim["claimant_id"])
        claimant_account = self._account_id(conn, claim["claimant_id"])
        return {
            "id": claim["id"],
            "escrow_id": claim["escrow_id"],
            "loan_id": claim["loan_id"],
            "claimant": {
                "id": claim["claimant_id"],
                "name": claimant["name"] if claimant else None,
            },
            "claimant_account_id": claimant_account,
            "amount": int(claim["amount"]),
            "description": claim["description"],
            "status": claim["status"],
            "created_at": iso(claim["created_at"]),
            "decided_at": iso(claim["decided_at"]),
            "decided_by": claim["decided_by"],
            "approved_amount": (
                int(claim["approved_amount"])
                if claim["approved_amount"] is not None
                else None
            ),
            "decision_note": claim["decision_note"],
        }

    def _escrow_view(
        self, conn: sqlite3.Connection, loan: sqlite3.Row, now: float
    ) -> dict:
        """Full guarantee state for one segment, including current handlers."""
        item = self._collectible(conn, loan["item_id"])
        escrow = self._escrow_for_loan(conn, loan["id"])
        amount = int(loan["guarantee_amount"] or 0)
        borrower_ref = self._holder_ref(conn, loan["borrower_id"])
        prospective_receiver = self._return_receiver_id(conn, item, loan)
        if escrow is None:
            return {
                "loan_id": loan["id"],
                "item_id": loan["item_id"],
                "guarantee_amount": amount,
                "status": "none",
                "borrower": borrower_ref,
                "return_receiver": self._holder_ref(conn, prospective_receiver),
                "claim": None,
                "window": None,
                "settlement": None,
            }
        claim = self._claim_for_escrow(conn, escrow["id"])
        window = None
        if escrow["claim_deadline"] is not None:
            window = {
                "opened_at": iso(escrow["returned_at"]),
                "deadline": iso(escrow["claim_deadline"]),
                "deadline_reached": now >= escrow["claim_deadline"],
                "seconds_remaining": max(0, int(escrow["claim_deadline"] - now)),
                "claim_filed": claim is not None,
            }
        settlement = None
        if escrow["status"] == ESCROW_RESOLVED and claim is not None:
            settlement = {
                "decision": claim["status"],
                "approved_amount": (
                    int(claim["approved_amount"])
                    if claim["approved_amount"] is not None
                    else 0
                ),
                "refunded_amount": amount - int(claim["approved_amount"] or 0),
                "decided_at": iso(claim["decided_at"]),
                "decided_by": claim["decided_by"],
                "note": claim["decision_note"],
            }
        elif escrow["status"] == ESCROW_RELEASED:
            settlement = {
                "decision": "released",
                "reason": escrow["release_reason"],
                "released_at": iso(escrow["released_at"]),
                "refunded_amount": amount,
            }
        receiver_id = escrow["return_receiver_id"] or prospective_receiver
        return {
            "loan_id": loan["id"],
            "item_id": loan["item_id"],
            "escrow_id": escrow["id"],
            "guarantee_amount": amount,
            "status": escrow["status"],
            "frozen_at": iso(escrow["frozen_at"]),
            "released_at": iso(escrow["released_at"]),
            "resolved_at": iso(escrow["resolved_at"]),
            "borrower": borrower_ref,
            # The actual receiver is fixed when the return is accepted; before
            # that the prospective receiver of the segment is shown.
            "return_receiver": self._holder_ref(conn, receiver_id),
            "return_receiver_actual": (
                self._holder_ref(conn, escrow["return_receiver_id"])
                if escrow["return_receiver_id"] is not None
                else None
            ),
            "window": window,
            "claim": self._claim_view(conn, claim, now) if claim is not None else None,
            "settlement": settlement,
        }

    # -- trustees ----------------------------------------------------------- #

    def create_trustee(
        self, trustee_token: str | None, name: str
    ) -> dict:
        now = self._now()
        with serialized_tx(self.db_path) as conn:
            self._sweep(conn, now)
            existing = conn.execute("SELECT COUNT(*) AS c FROM trustees").fetchone()["c"]
            created_by = None
            if existing:
                actor = self._trustee_by_token(conn, trustee_token)
                created_by = actor["id"]
            trustee_id = "T-" + uuid.uuid4().hex[:12]
            token = secrets.token_urlsafe(24)
            conn.execute(
                "INSERT INTO trustees (id, name, token, created_at, created_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (trustee_id, name, token, now, created_by),
            )
            self._log(
                conn, now, "TRUSTEE_CREATED", actor=trustee_id,
                trustee=trustee_id, bootstrap=existing == 0,
            )
            return {
                "id": trustee_id,
                "name": name,
                "token": token,
                "created_at": iso(now),
                "bootstrap": existing == 0,
                "created_by": created_by,
            }

    def list_trustees(self) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "created_at": iso(r["created_at"]),
                    "created_by": r["created_by"],
                }
                for r in conn.execute(
                    "SELECT * FROM trustees ORDER BY created_at, id"
                ).fetchall()
            ]

    def grant_points(
        self,
        trustee_token: str,
        holder_id: str,
        amount: int,
        reference: str,
    ) -> dict:
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ApiError(422, "INVALID_POINT_AMOUNT", "积分金额必须是正整数")
        reference = str(reference or "").strip()
        if not reference:
            raise ApiError(
                422, "MISSING_GRANT_REFERENCE",
                "每次发放必须带唯一发放编号 reference，用于幂等控制",
            )
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            trustee = self._trustee_by_token(conn, trustee_token)
            target = self._require_active_holder(conn, holder_id, "收款人")
            try:
                ledger_id = self._ledger(
                    conn, now, target["id"], LEDGER_GRANT, amount,
                    ref_kind="grant", ref_id=reference,
                    detail={"trustee_id": trustee["id"]},
                )
            except sqlite3.IntegrityError as exc:
                existing = conn.execute(
                    "SELECT * FROM point_ledger WHERE kind = ? AND ref_id = ?",
                    (LEDGER_GRANT, reference),
                ).fetchone()
                if existing is None:  # pragma: no cover - defensive
                    raise ApiError(409, "GRANT_REFERENCE_CONFLICT", "发放编号冲突") from exc
                if (
                    existing["account_id"] == target["id"]
                    and int(existing["amount"]) == amount
                ):
                    # Exact replay: settle once, report the original grant.
                    return {
                        "reference": reference,
                        "holder_id": target["id"],
                        "amount": amount,
                        "ledger_id": existing["id"],
                        "idempotent_replay": True,
                        "granted_at": iso(existing["at"]),
                        "available_points": self._available_points(conn, target["id"]),
                    }
                raise ApiError(
                    409,
                    "GRANT_REFERENCE_CONFLICT",
                    "同一发放编号已生效；重用编号但改变收款人或金额一律拒绝",
                    extra={
                        "reference": reference,
                        "existing_holder_id": existing["account_id"],
                        "existing_amount": int(existing["amount"]),
                    },
                ) from exc
            self._log(
                conn, now, "POINTS_GRANTED", actor=trustee["id"],
                trustee=trustee["id"], holder=target["id"],
                amount=amount, reference=reference, ledger=ledger_id,
            )
            return {
                "reference": reference,
                "holder_id": target["id"],
                "amount": amount,
                "ledger_id": ledger_id,
                "idempotent_replay": False,
                "granted_at": iso(now),
                "available_points": self._available_points(conn, target["id"]),
            }

    # -- point balances ----------------------------------------------------- #

    def _points_summary(self, conn: sqlite3.Connection, holder_id: str) -> dict:
        account_id = self._account_id(conn, holder_id)
        frozen = self._frozen_points(conn, holder_id)
        available = self._available_points(conn, holder_id)
        escrows = []
        for e in conn.execute(
            "SELECT * FROM point_escrows WHERE status = ? ORDER BY frozen_at, id",
            (ESCROW_FROZEN,),
        ).fetchall():
            if self._account_id(conn, e["borrower_id"]) != account_id:
                continue
            escrows.append(
                {
                    "escrow_id": e["id"],
                    "loan_id": e["loan_id"],
                    "item_id": e["item_id"],
                    "amount": int(e["amount"]),
                    "frozen_at": iso(e["frozen_at"]),
                    "claim_deadline": iso(e["claim_deadline"]),
                }
            )
        return {
            "account_id": account_id,
            "available_points": available,
            "frozen_points": frozen,
            "total_points": available + frozen,
            "open_guarantees": escrows,
        }

    def get_my_points(self, token: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            return self._points_summary(conn, holder["id"])

    def get_holder_points(self, trustee_token: str, holder_id: str) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            self._trustee_by_token(conn, trustee_token)
            if self._holder_by_id(conn, holder_id) is None:
                raise ApiError(404, "HOLDER_NOT_FOUND", f"持有人 {holder_id} 不存在")
            return self._points_summary(conn, holder_id)

    # -- claims ------------------------------------------------------------- #

    def file_claim(
        self, token: str, loan_id: str, amount: int, description: str
    ) -> dict:
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ApiError(422, "INVALID_CLAIM_AMOUNT", "索赔金额必须是正整数")
        description = str(description or "").strip()
        if not description:
            raise ApiError(422, "MISSING_CLAIM_DESCRIPTION", "报案必须说明损坏情况")
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            loan = self._loan(conn, loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"借展 {loan_id} 不存在")
            if loan["returned_at"] is None:
                raise ApiError(
                    409, "LOAN_NOT_RETURNED",
                    "该段尚未完成还物接收，不能就其提交损坏索赔",
                )
            escrow = self._escrow_for_loan(conn, loan_id)
            if escrow is None:
                raise ApiError(
                    409, "NO_GUARANTEE",
                    "该段没有约定担保积分（担保额为零），无可索赔的担保",
                )
            if escrow["status"] != ESCROW_FROZEN:
                raise ApiError(
                    409, "GUARANTEE_CLOSED",
                    f"该段担保已结束（{escrow['status']}），不能再报案",
                )
            if escrow["claim_deadline"] is None:
                raise ApiError(
                    409, "NO_CLAIM_WINDOW",
                    "该段为同账户结清而非实物交接，不进入索赔期",
                )
            receiver_account = self._account_id(
                conn, escrow["return_receiver_id"]
            )
            if self._account_id(conn, holder["id"]) != receiver_account:
                raise ApiError(
                    403, "NOT_CLAIM_AUTHORIZED",
                    "只有实际接收还物的人（含其合档后的账户）能提交该段索赔",
                )
            if self._claim_for_escrow(conn, escrow["id"]) is not None:
                raise ApiError(
                    409, "CLAIM_ALREADY_FILED",
                    "该段担保已有一笔索赔，每段只能报案一次",
                )
            if now >= escrow["claim_deadline"]:
                raise ApiError(
                    409, "CLAIM_WINDOW_CLOSED",
                    "48 小时索赔期已过，不能新报案；未报案的担保将全额退回借方",
                    extra={"claim_deadline": iso(escrow["claim_deadline"])},
                )
            if amount > int(escrow["amount"]):
                raise ApiError(
                    422, "CLAIM_EXCEEDS_GUARANTEE",
                    f"索赔金额不能超过担保额 {escrow['amount']}",
                )
            claim_id = "CL-" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO loan_claims (id, escrow_id, loan_id, claimant_id, "
                "amount, description, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    claim_id, escrow["id"], loan_id, escrow["return_receiver_id"],
                    amount, description, CLAIM_OPEN, now,
                ),
            )
            self._log(
                conn, now, "CLAIM_FILED", actor=holder["id"],
                claim=claim_id, escrow=escrow["id"], loan=loan_id,
                item=loan["item_id"], amount=amount,
            )
            claim = conn.execute(
                "SELECT * FROM loan_claims WHERE id = ?", (claim_id,)
            ).fetchone()
            return self._claim_view(conn, claim, now)

    def list_claims(
        self, trustee_token: str, status_filter: str | None = None
    ) -> list[dict]:
        allowed = {CLAIM_OPEN, CLAIM_APPROVED, CLAIM_REJECTED}
        if status_filter is not None and status_filter not in allowed:
            raise ApiError(
                422, "INVALID_STATUS", f"status 必须是 {sorted(allowed)} 之一"
            )
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            self._trustee_by_token(conn, trustee_token)
            sql = "SELECT * FROM loan_claims"
            params: list = []
            if status_filter is not None:
                sql += " WHERE status = ?"
                params.append(status_filter)
            sql += " ORDER BY created_at, id"
            return [
                self._claim_view(conn, r, now)
                for r in conn.execute(sql, tuple(params)).fetchall()
            ]

    def list_my_claims(self, token: str) -> list[dict]:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            holder = self._holder_by_token(conn, token)
            account_id = self._account_id(conn, holder["id"])
            rows = [
                r
                for r in conn.execute(
                    "SELECT * FROM loan_claims ORDER BY created_at, id"
                ).fetchall()
                if self._account_id(conn, r["claimant_id"]) == account_id
            ]
            return [self._claim_view(conn, r, now) for r in rows]

    def decide_claim(
        self,
        trustee_token: str,
        claim_id: str,
        decision: str,
        approved_amount: int | None,
        note: str | None,
    ) -> dict:
        if decision not in {CLAIM_APPROVED, CLAIM_REJECTED}:
            raise ApiError(
                422, "INVALID_CLAIM_DECISION",
                "decision 必须是 approved 或 rejected",
            )
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            trustee = self._trustee_by_token(conn, trustee_token)
            claim = conn.execute(
                "SELECT * FROM loan_claims WHERE id = ?", (claim_id,)
            ).fetchone()
            if claim is None:
                raise ApiError(404, "CLAIM_NOT_FOUND", f"索赔 {claim_id} 不存在")
            if claim["status"] != CLAIM_OPEN:
                raise ApiError(
                    409, "CLAIM_ALREADY_DECIDED",
                    f"该索赔已结案（{claim['status']}），不能重复结案",
                )
            escrow = conn.execute(
                "SELECT * FROM point_escrows WHERE id = ?", (claim["escrow_id"],)
            ).fetchone()
            if escrow is None or escrow["status"] != ESCROW_FROZEN:
                raise ApiError(
                    409, "GUARANTEE_CLOSED",
                    "对应担保已不在冻结状态，无法结案",
                )
            amount = int(escrow["amount"])
            if decision == CLAIM_APPROVED:
                if (
                    not isinstance(approved_amount, int)
                    or isinstance(approved_amount, bool)
                    or approved_amount <= 0
                ):
                    raise ApiError(
                        422, "INVALID_APPROVED_AMOUNT",
                        "核准金额必须是不超过索赔额的正整数",
                    )
                if approved_amount > int(claim["amount"]):
                    raise ApiError(
                        422, "APPROVAL_EXCEEDS_CLAIM",
                        f"核准金额不能超过索赔额 {claim['amount']}",
                    )
                payout = approved_amount
            else:
                payout = 0
            refund = amount - payout
            borrower_account = self._account_id(conn, escrow["borrower_id"])
            claimant_account = self._account_id(conn, claim["claimant_id"])

            # Terminal state first; the unique per-escrow ledger indexes make
            # the money movement exactly-once even against a duplicate request.
            cur = conn.execute(
                "UPDATE point_escrows SET status = ?, resolved_at = ? "
                "WHERE id = ? AND status = ?",
                (ESCROW_RESOLVED, now, escrow["id"], ESCROW_FROZEN),
            )
            if cur.rowcount == 0:  # pragma: no cover - guarded by claim status
                raise ApiError(409, "GUARANTEE_CLOSED", "担保已结案")
            conn.execute(
                "UPDATE loan_claims SET status = ?, decided_at = ?, decided_by = ?, "
                "approved_amount = ?, decision_note = ? WHERE id = ?",
                (
                    decision, now, trustee["id"], payout, note, claim["id"],
                ),
            )
            if payout > 0:
                self._ledger(
                    conn, now, claimant_account, LEDGER_PAYOUT, payout,
                    ref_kind="escrow", ref_id=escrow["id"],
                    detail={"claim_id": claim["id"], "loan_id": escrow["loan_id"]},
                )
            if refund > 0:
                self._ledger(
                    conn, now, borrower_account, LEDGER_REFUND, refund,
                    ref_kind="escrow", ref_id=escrow["id"],
                    detail={"claim_id": claim["id"], "loan_id": escrow["loan_id"]},
                )
            self._log(
                conn, now, "CLAIM_DECIDED", actor=trustee["id"],
                claim=claim["id"], escrow=escrow["id"], loan=escrow["loan_id"],
                decision=decision, payout=payout, refund=refund,
                borrower_account=borrower_account,
                claimant_account=claimant_account,
            )
            loan = self._loan(conn, escrow["loan_id"])
            return self._escrow_view(conn, loan, now)

    def get_guarantee(
        self,
        loan_id: str,
        holder_token: str | None = None,
        trustee_token: str | None = None,
    ) -> dict:
        """Guarantee state visible only to the involved parties and trustees."""
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            self._sweep(conn, now)
            loan = self._loan(conn, loan_id)
            if loan is None:
                raise ApiError(404, "LOAN_NOT_FOUND", f"借展 {loan_id} 不存在")
            item = self._collectible(conn, loan["item_id"])
            is_trustee = False
            holder_account = None
            if trustee_token:
                self._trustee_by_token(conn, trustee_token)
                is_trustee = True
            if holder_token:
                holder = self._holder_by_token(conn, holder_token)
                holder_account = self._account_id(conn, holder["id"])
            if not is_trustee:
                if holder_account is None:
                    raise ApiError(
                        401, "MISSING_TOKEN",
                        "查看担保状态需要会员令牌或理事令牌",
                    )
                escrow = self._escrow_for_loan(conn, loan_id)
                receiver_id = (
                    escrow["return_receiver_id"]
                    if escrow is not None and escrow["return_receiver_id"]
                    else self._return_receiver_id(conn, item, loan)
                )
                allowed = {
                    self._account_id(conn, loan["borrower_id"]),
                    self._account_id(conn, receiver_id),
                }
                if holder_account not in allowed:
                    raise ApiError(
                        403, "NOT_GUARANTEE_PARTY",
                        "担保状态只对该段借方、实际还物接收方与理事公开",
                    )
            return self._escrow_view(conn, loan, now)

    def tick(self) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            swept = self._sweep(conn, now)
        return {"now": iso(now), **swept}
