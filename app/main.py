"""FastAPI application exposing the swap service over HTTP.

Authentication is intentionally lightweight: each holder gets a bearer token
(``X-Holder-Token``) when created.  Tokens are shown once at creation and
never returned by list endpoints.  No payment, valuation or automatic
matching endpoints exist; proposals are always authored explicitly by a
participant.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .clock import Clock, iso, parse_epoch
from .db import init_db
from .service import ApiError, SwapService


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #


class HolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class CollectibleCreate(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)


class HolderMerge(BaseModel):
    """Proof of control of both profiles plus the one to keep.

    ``keep_token`` and ``merge_token`` are the bearer tokens of the two
    accounts; they must match the ids given.  ``keep_holder_id`` survives;
    ``merge_holder_id`` is disabled.
    """

    keep_holder_id: str = Field(min_length=1)
    keep_token: str = Field(min_length=1)
    merge_holder_id: str = Field(min_length=1)
    merge_token: str = Field(min_length=1)


class CycleEntry(BaseModel):
    holder_id: str = Field(min_length=1)
    item_id: str = Field(min_length=1)


class ProposalCreate(BaseModel):
    cycle: list[CycleEntry]
    expires_at: str | float | None = None
    ttl_seconds: float | None = Field(default=None, gt=0)


class LoanOfferCreate(BaseModel):
    item_id: str = Field(min_length=1)
    to_holder_id: str = Field(min_length=1)
    expires_at: str | float | None = None
    ttl_seconds: float | None = Field(default=None, gt=0)


class ClockSet(BaseModel):
    mode: str
    now: str | float | None = None
    offset_seconds: float | None = None
    advance_seconds: float | None = None


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #


def create_app(
    db_path: str | None = None,
    clock: Clock | None = None,
    enable_clock_api: bool | None = None,
) -> FastAPI:
    db_path = db_path or os.environ.get("SWAP_DB", "swap.db")
    if clock is None:
        mode = os.environ.get("SWAP_CLOCK_MODE", "real")
        now = os.environ.get("SWAP_CLOCK_NOW")
        clock = Clock(mode=mode, now=parse_epoch(now) if now else None)
    if enable_clock_api is None:
        enable_clock_api = os.environ.get("SWAP_DISABLE_CLOCK_API", "") not in {"1", "true"}

    service = SwapService(db_path=db_path, clock=clock)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(db_path)
        yield

    app = FastAPI(
        title="无现金收藏品循环互换服务",
        description=(
            "由参与者提出至少三人循环方案的收藏品互换服务。"
            "无自动撮合、无估价、无支付。"
        ),
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.clock = clock
    app.state.db_path = db_path

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.payload())

    def token_header(x_holder_token: str | None) -> str:
        if not x_holder_token:
            raise ApiError(401, "MISSING_TOKEN", "缺少 X-Holder-Token 请求头")
        return x_holder_token

    # -- holders ----------------------------------------------------------- #

    @app.post("/holders", status_code=201)
    def create_holder(body: HolderCreate) -> dict:
        return service.create_holder(body.name)

    @app.get("/holders")
    def list_holders() -> list[dict]:
        return service.list_holders()

    @app.get("/holders/{holder_id}")
    def get_holder(holder_id: str) -> dict:
        """Resolve an old merged id to the account that is effective today."""
        return service.get_holder(holder_id)

    @app.post("/holders/merge")
    def merge_holders(body: HolderMerge) -> dict:
        """Merge two profiles after proving control of both tokens.

        The kept account continues all business; the other token stops
        authenticating and its id only resolves to the kept account.
        """
        return service.merge_holders(
            body.keep_token,
            body.merge_token,
            body.keep_holder_id,
            body.merge_holder_id,
        )

    # -- collectibles ------------------------------------------------------ #

    @app.post("/collectibles", status_code=201)
    def create_collectible(
        body: CollectibleCreate,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        return service.create_collectible(token_header(x_holder_token), body.id, body.name)

    @app.get("/collectibles")
    def list_collectibles() -> list[dict]:
        return service.list_collectibles()

    @app.get("/collectibles/{item_id}")
    def get_collectible(item_id: str) -> dict:
        return service.get_collectible(item_id)

    @app.get("/collectibles/{item_id}/history")
    def collectible_history(item_id: str) -> dict:
        return service.collectible_history(item_id)

    # -- proposals --------------------------------------------------------- #

    @app.post("/proposals", status_code=201)
    def create_proposal(
        body: ProposalCreate,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        return service.create_proposal(
            token_header(x_holder_token),
            [e.model_dump() for e in body.cycle],
            body.expires_at,
            body.ttl_seconds,
        )

    @app.get("/proposals")
    def list_proposals(status: str | None = Query(default=None)) -> list[dict]:
        allowed = {"open", "settled", "rejected", "expired", "invalidated"}
        if status is not None and status not in allowed:
            raise ApiError(422, "INVALID_STATUS", f"status 必须是 {sorted(allowed)} 之一")
        return service.list_proposals(status)

    @app.get("/proposals/{proposal_id}")
    def get_proposal(proposal_id: str) -> dict:
        return service.get_proposal(proposal_id)

    @app.post("/proposals/{proposal_id}/confirm")
    def confirm(
        proposal_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        return service.confirm(token_header(x_holder_token), proposal_id)

    @app.post("/proposals/{proposal_id}/withdraw")
    def withdraw(
        proposal_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        return service.withdraw(token_header(x_holder_token), proposal_id)

    @app.post("/proposals/{proposal_id}/reject")
    def reject(
        proposal_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        return service.reject(token_header(x_holder_token), proposal_id)

    # -- touring loans (借展) ---------------------------------------------- #

    @app.post("/loans/offers", status_code=201)
    def create_loan_offer(
        body: LoanOfferCreate,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        """Lend an idle item (owner) or re-loan a held item (custodian)."""
        return service.create_loan_offer(
            token_header(x_holder_token),
            body.item_id,
            body.to_holder_id,
            body.expires_at,
            body.ttl_seconds,
        )

    @app.get("/loans/offers")
    def list_loan_offers(
        item_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
    ) -> list[dict]:
        allowed = {"pending", "accepted", "expired", "void"}
        if status is not None and status not in allowed:
            raise ApiError(422, "INVALID_STATUS", f"status 必须是 {sorted(allowed)} 之一")
        return service.list_loan_offers(item_id, status)

    @app.post("/loans/offers/{offer_id}/accept")
    def accept_loan_offer(
        offer_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        """Only the named recipient can accept; acceptance performs the handoff."""
        return service.accept_loan_offer(token_header(x_holder_token), offer_id)

    @app.get("/collectibles/{item_id}/loans")
    def get_loan_chain(item_id: str) -> dict:
        """Custodian, every outstanding return obligation and next handoff."""
        return service.get_loan_chain(item_id)

    @app.get("/loans/{loan_id}")
    def get_loan(loan_id: str) -> dict:
        return service.get_loan(loan_id)

    @app.post("/loans/{loan_id}/recall")
    def recall_loan(
        loan_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        """Recall one effective loan; freezes it and its downstream subtree."""
        return service.recall_loan(token_header(x_holder_token), loan_id)

    @app.post("/loans/{loan_id}/return-requests", status_code=201)
    def request_return(
        loan_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        """Custodian offers the physical item back for this latest segment."""
        return service.request_return(token_header(x_holder_token), loan_id)

    @app.post("/loans/return-requests/{request_id}/accept")
    def accept_return(
        request_id: str,
        x_holder_token: str | None = Header(default=None),
    ) -> dict:
        """Only the return receiver can complete the physical return."""
        return service.accept_return(token_header(x_holder_token), request_id)

    # -- clock / housekeeping --------------------------------------------- #

    @app.get("/clock")
    def get_clock() -> dict:
        return clock.describe()

    @app.post("/clock")
    def set_clock(body: ClockSet) -> dict:
        if not enable_clock_api:
            raise ApiError(403, "CLOCK_API_DISABLED", "此部署未开放时钟控制接口")
        now = clock.now()
        if body.mode == "real":
            clock.set_real()
        elif body.mode == "fixed":
            if body.now is None:
                raise ApiError(422, "MISSING_NOW", "fixed 模式需要 now")
            try:
                clock.set_fixed(parse_epoch(body.now))
            except (ValueError, TypeError) as exc:
                raise ApiError(422, "INVALID_NOW", f"now 无法解析: {exc}")
        elif body.mode == "offset":
            if body.offset_seconds is None:
                raise ApiError(422, "MISSING_OFFSET", "offset 模式需要 offset_seconds")
            clock.set_offset(body.offset_seconds)
        else:
            raise ApiError(422, "INVALID_CLOCK_MODE", "mode 必须是 real / fixed / offset")
        if body.advance_seconds is not None:
            clock.advance(body.advance_seconds)
        described = clock.describe()
        try:
            tick = service.tick()
        except Exception:  # pragma: no cover - tick should not fail
            tick = None
        return {"clock": described, "sweep": tick, "previous_now": iso(now)}

    @app.post("/tick")
    def tick() -> dict:
        """Finalise any proposal whose deadline has already passed."""
        return service.tick()

    @app.get("/health")
    def health() -> dict:
        return service.health()

    return app


app = create_app()
