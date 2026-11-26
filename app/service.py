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
        """Finalise overdue proposals and holder-mismatch invalidations.

        Runs at the beginning of every request transaction.  A request that
        observes a deadline or an invalidated cycle therefore never acts on
        stale confirmations.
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
        return {"expired": expired, "invalidated": invalidated}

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
        return {
            "id": item["id"],
            "name": item["name"],
            "holder": {"id": item["holder_id"], "name": holder["name"] if holder else None},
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

    def tick(self) -> dict:
        with serialized_tx(self.db_path) as conn:
            now = self._now()
            swept = self._sweep(conn, now)
        return {"now": iso(now), **swept}
