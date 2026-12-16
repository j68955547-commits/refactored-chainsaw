"""Plans, quotes, and the human order ticket. Amounts stay decimal strings."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal

from desk.decimals import D, dec_str, q8, q9
from desk.states import State


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _aware(value).isoformat()


@dataclass(frozen=True)
class MarketSnapshot:
    mint: str
    ticker: str
    name: str
    pool_address: str
    quote_mint: str
    quote_depth_sol: Decimal
    price_sol: Decimal
    spread: Decimal
    pool_created_at: datetime
    fetched_at: datetime
    sources: tuple[str, ...]
    can_sell: bool
    freeze_authority_set: bool
    transfer_fee_bps: int
    sell_note: str
    ticker_conflict: bool
    payload_sha256: str

    def proof_body(self) -> dict[str, object]:
        return {
            "mint": self.mint,
            "ticker": self.ticker,
            "name": self.name,
            "pool_address": self.pool_address,
            "quote_mint": self.quote_mint,
            "quote_depth_sol": dec_str(self.quote_depth_sol),
            "price_sol": dec_str(self.price_sol),
            "spread": dec_str(self.spread),
            "pool_created_at": _iso(self.pool_created_at),
            "fetched_at": _iso(self.fetched_at),
            "sources": list(self.sources),
            "can_sell": self.can_sell,
            "freeze_authority_set": self.freeze_authority_set,
            "transfer_fee_bps": self.transfer_fee_bps,
            "sell_note": self.sell_note,
            "ticker_conflict": self.ticker_conflict,
        }

    def sealed(self) -> MarketSnapshot:
        snap = replace(
            self,
            ticker=self.ticker.upper(),
            quote_depth_sol=q9(self.quote_depth_sol),
            price_sol=q9(self.price_sol),
            spread=q8(self.spread),
            sources=tuple(sorted(set(self.sources))),
            pool_created_at=_aware(self.pool_created_at),
            fetched_at=_aware(self.fetched_at),
            payload_sha256="",
        )
        return replace(snap, payload_sha256=compute_hash(snap))

    def refreshed(self, fetched_at: datetime) -> MarketSnapshot:
        return replace(self, fetched_at=_aware(fetched_at), payload_sha256="").sealed()


def compute_hash(snapshot: MarketSnapshot) -> str:
    raw = json.dumps(snapshot.proof_body(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def snapshot_to_dict(snapshot: MarketSnapshot) -> dict[str, object]:
    body = snapshot.proof_body()
    body["payload_sha256"] = snapshot.payload_sha256
    return body


def snapshot_from_dict(data: dict[str, object]) -> MarketSnapshot:
    snap = MarketSnapshot(
        mint=str(data["mint"]),
        ticker=str(data["ticker"]),
        name=str(data["name"]),
        pool_address=str(data["pool_address"]),
        quote_mint=str(data["quote_mint"]),
        quote_depth_sol=D(data["quote_depth_sol"], name="quote_depth_sol"),
        price_sol=D(data["price_sol"], name="price_sol"),
        spread=D(data["spread"], name="spread"),
        pool_created_at=_aware(datetime.fromisoformat(str(data["pool_created_at"]))),
        fetched_at=_aware(datetime.fromisoformat(str(data["fetched_at"]))),
        sources=tuple(str(item) for item in data["sources"]),  # type: ignore[arg-type]
        can_sell=bool(data["can_sell"]),
        freeze_authority_set=bool(data["freeze_authority_set"]),
        transfer_fee_bps=int(data["transfer_fee_bps"]),
        sell_note=str(data["sell_note"]),
        ticker_conflict=bool(data["ticker_conflict"]),
        payload_sha256=str(data["payload_sha256"]),
    )
    if compute_hash(snap) != snap.payload_sha256:
        raise ValueError("snapshot hash mismatch")
    return snap


@dataclass(frozen=True)
class Thesis:
    summary: str
    invalidation: str
    exit_plan: str
    evidence_sha256: str
    proposed_size_sol: Decimal

    def to_dict(self) -> dict[str, str]:
        return {
            "summary": self.summary,
            "invalidation": self.invalidation,
            "exit_plan": self.exit_plan,
            "evidence_sha256": self.evidence_sha256,
            "proposed_size_sol": dec_str(self.proposed_size_sol),
        }

    @staticmethod
    def from_dict(data: dict[str, object]) -> Thesis:
        return Thesis(
            summary=str(data["summary"]),
            invalidation=str(data["invalidation"]),
            exit_plan=str(data["exit_plan"]),
            evidence_sha256=str(data["evidence_sha256"]),
            proposed_size_sol=D(data["proposed_size_sol"], name="proposed_size_sol"),
        )


@dataclass(frozen=True)
class Ticket:
    mint: str
    side: str
    sol_amount: Decimal
    slippage_bps: int
    url: str
    expires_at: datetime

    def to_dict(self) -> dict[str, object]:
        return {
            "mint": self.mint,
            "side": self.side,
            "sol_amount": dec_str(self.sol_amount),
            "slippage_bps": self.slippage_bps,
            "url": self.url,
            "expires_at": _iso(self.expires_at),
        }

    @staticmethod
    def from_dict(data: dict[str, object]) -> Ticket:
        return Ticket(
            mint=str(data["mint"]),
            side=str(data["side"]),
            sol_amount=D(data["sol_amount"], name="sol_amount"),
            slippage_bps=int(data["slippage_bps"]),
            url=str(data["url"]),
            expires_at=_aware(datetime.fromisoformat(str(data["expires_at"]))),
        )


@dataclass
class Plan:
    id: str
    state: State
    snapshot: MarketSnapshot
    spotted_by: str
    created_at: datetime
    thesis: Thesis | None = None
    proposed_size_sol: Decimal | None = None
    size_sol: Decimal | None = None
    stop_loss_sol: Decimal | None = None
    limiting_cap: str = ""
    size_reduced: bool = False
    ticket: Ticket | None = None
    signature: str | None = None
    submit_count: int = 0
    skeptic_passed: bool = False
    skeptic_actor_id: str = ""
    reasons: list[str] = field(default_factory=list)
    reason_detail: str = ""
    expires_at: datetime | None = None
    confirmed_slot: int | None = None

    @property
    def mint(self) -> str:
        return self.snapshot.mint

    @property
    def ticker(self) -> str:
        return self.snapshot.ticker
