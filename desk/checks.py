"""Fail-closed quote checks. Any miss is a reason to refuse the trade."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from desk.base58 import is_pubkey
from desk.config import Settings
from desk.decimals import q9
from desk.models import MarketSnapshot, compute_hash

_PRIORITY = (
    "no_proof",
    "ticker_mint_mismatch",
    "quote_asset",
    "stale_quote",
    "pool_too_new",
    "thin_pool",
    "spread",
    "blocked_exit",
    "duplicate_signal",
    "max_open_plans",
    "pool_not_allowlisted",
    "daily_loss_limit",
    "tool_broken",
)


@dataclass(frozen=True)
class CheckFailure:
    code: str
    detail: str


def sort_failures(failures: list[CheckFailure]) -> list[CheckFailure]:
    order = {code: index for index, code in enumerate(_PRIORITY)}
    return sorted(failures, key=lambda item: order.get(item.code, 100))


def evaluate(
    snapshot: MarketSnapshot,
    settings: Settings,
    *,
    now: datetime,
    size: Decimal,
) -> list[CheckFailure]:
    failures: list[CheckFailure] = []
    if compute_hash(snapshot) != snapshot.payload_sha256:
        failures.append(CheckFailure("no_proof", "quote hash does not match its body"))
    sources = set(snapshot.sources)
    if "pump.fun" not in sources or "dexscreener" not in sources:
        failures.append(CheckFailure("no_proof", "both pump.fun and dexscreener are required"))
    if not is_pubkey(snapshot.mint) or not is_pubkey(snapshot.pool_address):
        failures.append(CheckFailure("no_proof", "mint or pool is not a public address"))
    if not snapshot.ticker or snapshot.quote_depth_sol < 0 or snapshot.spread < 0:
        failures.append(CheckFailure("no_proof", "quote is incomplete"))
    pins = settings.pin_map()
    pinned = pins.get(snapshot.ticker)
    if snapshot.ticker_conflict or (pinned is not None and pinned != snapshot.mint):
        failures.append(
            CheckFailure(
                "ticker_mint_mismatch",
                f"{snapshot.ticker} is not this mint",
            )
        )
    if snapshot.quote_mint not in settings.accepted_quote_mints():
        failures.append(CheckFailure("quote_asset", "pool is not quoted in SOL"))
    age = (now - snapshot.fetched_at).total_seconds()
    if age < -5 or age > settings.MAX_QUOTE_AGE:
        failures.append(CheckFailure("stale_quote", f"quote age {age:.0f}s"))
    pool_age = (now - snapshot.pool_created_at).total_seconds()
    if pool_age < settings.MIN_POOL_AGE:
        failures.append(CheckFailure("pool_too_new", f"pool age {pool_age:.0f}s"))
    if snapshot.quote_depth_sol < settings.MIN_QUOTE_DEPTH:
        failures.append(
            CheckFailure(
                "thin_pool",
                f"depth {snapshot.quote_depth_sol} SOL",
            )
        )
    if snapshot.spread > settings.MAX_SPREAD:
        failures.append(CheckFailure("spread", f"spread {snapshot.spread}"))
    impact = _impact(size, snapshot.quote_depth_sol)
    blocked = (
        (not snapshot.can_sell)
        or snapshot.freeze_authority_set
        or snapshot.transfer_fee_bps >= 1000
        or impact > settings.MAX_PRICE_IMPACT
    )
    if blocked:
        note = snapshot.sell_note or "exit not proven"
        failures.append(CheckFailure("blocked_exit", note))
    return sort_failures(failures)


def _impact(size: Decimal, depth: Decimal) -> Decimal:
    if depth <= 0:
        return Decimal("1")
    return q9(size / depth)
