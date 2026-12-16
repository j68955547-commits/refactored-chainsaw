"""The six roles. Each function assumes the desk already checked who is calling."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from desk.config import Settings
from desk.decimals import q9
from desk.errors import NoTrade
from desk.models import MarketSnapshot, Thesis, Ticket

_ORDER = (
    "max_order_debit",
    "max_token_exposure",
    "daily_loss_limit",
    "max_price_impact",
)


@dataclass(frozen=True)
class SizeDecision:
    proposed: Decimal
    size: Decimal
    stop_loss: Decimal
    limiting: str
    reduced: bool


@dataclass(frozen=True)
class Challenge:
    ok: bool
    reasons: tuple[str, ...]


def write_thesis(snapshot: MarketSnapshot, settings: Settings, proposed: Decimal) -> Thesis:
    mint = snapshot.mint
    invalidation = (
        f"Invalid if {mint} ({snapshot.ticker}) quote is older than {settings.MAX_QUOTE_AGE}s, "
        f"pool depth falls under {settings.MIN_QUOTE_DEPTH} SOL, spread exceeds {settings.MAX_SPREAD}, "
        f"sell impact exceeds {settings.MAX_PRICE_IMPACT}, a freeze authority or transfer fee is set, "
        f"or this ticker is not bound to mint {mint}."
    )
    exit_plan = (
        f"A human sells on https://pump.fun/coin/{mint} if that invalidation hits. "
        f"The desk never sends the sell. Max loss is the full SOL debit. "
        f"Slippage cap {settings.MAX_SLIPPAGE_BPS} bps."
    )
    summary = (
        f"{snapshot.ticker} mint {mint} pool {snapshot.pool_address} "
        f"depth {snapshot.quote_depth_sol} SOL spread {snapshot.spread} "
        f"proof {snapshot.payload_sha256}."
    )
    return Thesis(
        summary=summary,
        invalidation=invalidation,
        exit_plan=exit_plan,
        evidence_sha256=snapshot.payload_sha256,
        proposed_size_sol=q9(proposed),
    )


def challenge_thesis(snapshot: MarketSnapshot, thesis: Thesis) -> Challenge:
    reasons: list[str] = []
    if snapshot.mint not in thesis.invalidation or len(thesis.invalidation) < 40:
        reasons.append("invalidation is missing or not tied to this mint")
    url = f"https://pump.fun/coin/{snapshot.mint}"
    if url not in thesis.exit_plan or "?" in thesis.exit_plan or "#" in thesis.exit_plan:
        reasons.append("exit plan is missing a clean pump.fun url")
    lowered = thesis.exit_plan.lower()
    if "fomo" in lowered or "referral" in lowered or "r=" in thesis.exit_plan:
        reasons.append("exit plan carries a referral")
    if thesis.evidence_sha256 != snapshot.payload_sha256:
        reasons.append("thesis evidence does not match the quote hash")
    if thesis.proposed_size_sol <= 0:
        reasons.append("proposed size is not positive")
    return Challenge(ok=not reasons, reasons=tuple(reasons))


def clamp_size(
    proposed: Decimal,
    settings: Settings,
    snapshot: MarketSnapshot,
    *,
    remaining_daily: Decimal,
    remaining_exposure: Decimal,
) -> SizeDecision:
    """Return a size at or below the proposal and every cap. Never above."""
    proposed_q = q9(proposed)
    if proposed_q <= 0:
        raise NoTrade("proposed size must be positive")
    depth_cap = q9(snapshot.quote_depth_sol * settings.MAX_PRICE_IMPACT)
    caps = {
        "proposed": proposed_q,
        "max_order_debit": settings.MAX_ORDER_DEBIT,
        "max_token_exposure": q9(remaining_exposure),
        "daily_loss_limit": q9(remaining_daily),
        "max_price_impact": depth_cap,
    }
    final = min(caps.values())
    if final > proposed_q:
        raise NoTrade("risk raised size")
    limiters = [name for name in _ORDER if caps[name] == final and final < proposed_q]
    limiting = limiters[0] if limiters else "proposed"
    return SizeDecision(
        proposed=proposed_q,
        size=final,
        stop_loss=final,
        limiting=limiting,
        reduced=final < proposed_q,
    )


def order_url(mint: str) -> str:
    url = f"https://pump.fun/coin/{mint}"
    if "?" in url or "#" in url or not url.startswith("https://pump.fun/coin/"):
        raise NoTrade("refusing a ticket url that is not the plain coin page")
    return url


def build_ticket(
    *,
    mint: str,
    sol_amount: Decimal,
    slippage_bps: int,
    now: datetime,
    ttl_seconds: int,
) -> Ticket:
    if sol_amount <= 0:
        raise NoTrade("ticket size must be positive")
    if slippage_bps < 1:
        raise NoTrade("slippage missing")
    return Ticket(
        mint=mint,
        side="buy",
        sol_amount=q9(sol_amount),
        slippage_bps=slippage_bps,
        url=order_url(mint),
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
