"""Build one quote from public pump.fun and DexScreener payloads.

Both sources are required. If they disagree, or either call fails, there is
no snapshot and therefore no trade.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote

from desk.base58 import is_pubkey
from desk.clock import Clock
from desk.config import Settings
from desk.decimals import D
from desk.errors import ToolBroken, TransportError
from desk.http import get_json
from desk.models import MarketSnapshot, snapshot_from_dict
from desk.rpc import PublicRpc

PUMP_HOST = "frontend-api-v3.pump.fun"
DEX_HOST = "api.dexscreener.com"
DISCOVER_LIMIT = 3
_REQUIRED_SOURCES = ("dexscreener", "pump.fun")


def parse_time(value: object) -> datetime:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ToolBroken("timestamp missing") from exc
    if number > 10_000_000_000:
        number = number // 1000
    return datetime.fromtimestamp(number, tz=timezone.utc)


def build_snapshot(
    *,
    pump: dict[str, object],
    pairs: list[object],
    mint: str,
    freeze_authority_set: bool,
    fetched_at: datetime,
    quote_mints: frozenset[str],
) -> MarketSnapshot:
    if pump.get("mint") != mint or not is_pubkey(mint):
        raise ToolBroken("pump.fun payload is not this mint")
    ticker = str(pump.get("symbol") or "").upper()
    if not ticker:
        raise ToolBroken("pump.fun ticker missing")
    pair = _select_pair(pairs, mint, quote_mints, str(pump.get("pool_address") or pump.get("pump_swap_pool") or ""))
    dex_ticker = str((pair.get("baseToken") or {}).get("symbol") or "").upper()
    if dex_ticker != ticker:
        raise ToolBroken("ticker mismatch between pump.fun and dexscreener")
    pool = str(pair.get("pairAddress") or "")
    if not is_pubkey(pool):
        raise ToolBroken("pool address missing")
    pump_usd = _positive(pump.get("price_usd"), "pump price")
    dex_usd = _positive(pair.get("priceUsd"), "dex price")
    price_sol = _positive(pair.get("priceNative"), "sol price")
    spread = abs(pump_usd - dex_usd) / min(pump_usd, dex_usd)
    depth = _depth(pump, pump_usd, price_sol, pair)
    quote_mint = str((pair.get("quoteToken") or {}).get("address") or "")
    if quote_mint not in quote_mints:
        raise ToolBroken("quote asset is not SOL")
    created = pair.get("pairCreatedAt")
    if created is None:
        raise ToolBroken("pool age missing")
    sell_note, can_sell, fee_bps = _sellability(pump, pair, freeze_authority_set)
    return MarketSnapshot(
        mint=mint,
        ticker=ticker,
        name=str(pump.get("name") or ticker),
        pool_address=pool,
        quote_mint=quote_mint,
        quote_depth_sol=depth,
        price_sol=price_sol,
        spread=spread,
        pool_created_at=parse_time(created),
        fetched_at=fetched_at,
        sources=_REQUIRED_SOURCES,
        can_sell=can_sell,
        freeze_authority_set=freeze_authority_set,
        transfer_fee_bps=fee_bps,
        sell_note=sell_note,
        ticker_conflict=False,
        payload_sha256="",
    ).sealed()


class LiveMarket:
    def __init__(self, settings: Settings, clock: Clock, rpc: PublicRpc) -> None:
        self.settings = settings
        self.clock = clock
        self.rpc = rpc
        self.problems: list[str] = []
        self._hosts = frozenset({PUMP_HOST, DEX_HOST})

    def discover(self) -> list[MarketSnapshot]:
        self.problems = []
        mints = list(self.settings.WATCHLIST_MINTS) or self._latest_mints()
        snapshots: list[MarketSnapshot] = []
        for mint in mints[: DISCOVER_LIMIT if not self.settings.WATCHLIST_MINTS else 10]:
            try:
                snapshots.append(self.snapshot_for(mint))
            except ToolBroken as exc:
                self.problems.append(f"{mint}: {exc}")
        return _mark_ticker_conflicts(snapshots)

    def snapshot_for(self, mint: str) -> MarketSnapshot:
        if not is_pubkey(mint):
            raise ToolBroken("mint is not a public address")
        try:
            pump_rows = get_json(_pump_search_url(mint), allowed_hosts=self._hosts)
            dex_body = get_json(_dex_url(mint), allowed_hosts=self._hosts)
            frozen = self.rpc.freeze_authority_set(mint)
        except TransportError as exc:
            raise ToolBroken(str(exc)) from exc
        pump = _exact_coin(pump_rows, mint)
        pairs = dex_body.get("pairs") if isinstance(dex_body, dict) else None
        if not isinstance(pairs, list) or not pairs:
            raise ToolBroken("dexscreener returned no pairs")
        return build_snapshot(
            pump=pump,
            pairs=pairs,
            mint=mint,
            freeze_authority_set=frozen,
            fetched_at=self.clock.now(),
            quote_mints=self.settings.accepted_quote_mints(),
        )

    def _latest_mints(self) -> list[str]:
        # currently-live coins are the ones that also show up on DexScreener.
        # Brand-new launches have no second source, so they are not scouting input.
        url = (
            "https://frontend-api-v3.pump.fun/coins/currently-live"
            "?offset=0&limit=5&includeNsfw=false"
        )
        try:
            rows = get_json(url, allowed_hosts=self._hosts)
        except TransportError as exc:
            raise ToolBroken(str(exc)) from exc
        if not isinstance(rows, list):
            raise ToolBroken("pump.fun feed was not a list")
        mints: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("is_banned") or row.get("nsfw") or row.get("hidden"):
                continue
            if row.get("initialized") is False:
                continue
            mint = row.get("mint")
            if isinstance(mint, str) and is_pubkey(mint) and mint not in mints:
                mints.append(mint)
        return mints[:DISCOVER_LIMIT]


class FixtureFeed:
    """Local snapshots for tests and dry runs. Not live proof."""

    def __init__(self, snapshots: list[MarketSnapshot]) -> None:
        self.snapshots = snapshots
        self.problems: list[str] = []

    def discover(self) -> list[MarketSnapshot]:
        return list(self.snapshots)

    def snapshot_for(self, mint: str) -> MarketSnapshot:
        raise ToolBroken("fixture mode cannot prove a live quote")


def load_fixture(path: object) -> list[MarketSnapshot]:
    import json
    from pathlib import Path

    text = Path(path).read_text(encoding="utf-8")
    raw = json.loads(text)
    if not isinstance(raw, list):
        raise ToolBroken("fixture must be a list of snapshots")
    return [snapshot_from_dict(item) for item in raw]


def _pump_search_url(mint: str) -> str:
    return (
        "https://frontend-api-v3.pump.fun/coins/search-unrestricted"
        f"?searchTerm={quote(mint, safe='')}&offset=0&limit=10&includeNsfw=false"
    )


def _dex_url(mint: str) -> str:
    return f"https://api.dexscreener.com/latest/dex/tokens/{quote(mint, safe='')}"


def _exact_coin(rows: object, mint: str) -> dict[str, object]:
    if not isinstance(rows, list):
        raise ToolBroken("pump.fun payload was not a list")
    for row in rows:
        if isinstance(row, dict) and row.get("mint") == mint:
            return row
    raise ToolBroken("pump.fun response did not contain this mint")


def _select_pair(
    pairs: list[object],
    mint: str,
    quote_mints: frozenset[str],
    pump_pool: str,
) -> dict[str, object]:
    chosen: list[dict[str, object]] = []
    for item in pairs:
        if not isinstance(item, dict):
            continue
        base = item.get("baseToken") if isinstance(item.get("baseToken"), dict) else {}
        quote = item.get("quoteToken") if isinstance(item.get("quoteToken"), dict) else {}
        if base.get("address") != mint:
            continue
        if quote.get("address") not in quote_mints:
            continue
        if item.get("chainId") not in (None, "solana"):
            continue
        liquidity = item.get("liquidity") if isinstance(item.get("liquidity"), dict) else {}
        if "quote" not in liquidity or not item.get("pairAddress"):
            continue
        chosen.append(item)
    if not chosen:
        raise ToolBroken("no SOL pair for this mint")
    if pump_pool:
        matched = [item for item in chosen if item.get("pairAddress") == pump_pool]
        if not matched:
            raise ToolBroken("pump.fun pool and dexscreener pool disagree")
        return matched[0]
    return max(chosen, key=lambda item: D((item.get("liquidity") or {}).get("quote"), name="depth"))


def _positive(value: object, name: str) -> Decimal:
    try:
        number = D(value, name=name)
    except Exception as exc:
        raise ToolBroken(f"{name} missing") from exc
    if number <= 0:
        raise ToolBroken(f"{name} missing")
    return number


def _depth(pump: dict[str, object], pump_usd: Decimal, price_sol: Decimal, pair: dict[str, object]) -> Decimal:
    liquidity = pair.get("liquidity") if isinstance(pair.get("liquidity"), dict) else {}
    dex_depth = _positive(liquidity.get("quote"), "dex depth")
    canonical = pump.get("canonical_pool_liquidity_usd")
    if canonical is None:
        raise ToolBroken("pump liquidity missing")
    canonical_usd = _positive(canonical, "pump liquidity")
    sol_usd = pump_usd / price_sol
    if sol_usd <= 0:
        raise ToolBroken("sol price missing")
    pump_depth = canonical_usd / sol_usd
    larger = max(dex_depth, pump_depth)
    if abs(dex_depth - pump_depth) / larger > Decimal("0.5"):
        raise ToolBroken("pool depth sources disagree")
    return min(dex_depth, pump_depth)


def _sellability(
    pump: dict[str, object],
    pair: dict[str, object],
    freeze_authority_set: bool,
) -> tuple[str, bool, int]:
    reasons: list[str] = []
    fee_raw = pump.get("transfer_fee_bps") or 0
    try:
        fee_bps = int(fee_raw)
    except (TypeError, ValueError):
        fee_bps = 1000
        reasons.append("transfer fee unreadable")
    if pump.get("is_banned"):
        reasons.append("banned")
    if pump.get("hidden"):
        reasons.append("hidden")
    if pump.get("initialized") is False:
        reasons.append("not initialized")
    if pump.get("transfer_hook_program"):
        reasons.append("transfer hook")
    if fee_bps >= 1000:
        reasons.append("transfer fee")
    if freeze_authority_set:
        reasons.append("freeze authority")
    verdict = pump.get("security_verdict")
    if isinstance(verdict, dict) and verdict.get("verdict") in {"block", "deny", "honeypot", "blocked"}:
        reasons.append("security verdict blocks exit")
    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    window = txns.get("h1") if isinstance(txns.get("h1"), dict) else txns.get("h24")
    sells = window.get("sells") if isinstance(window, dict) else None
    if sells is None:
        reasons.append("sell count missing")
    else:
        try:
            sell_count = int(sells)
        except (TypeError, ValueError):
            sell_count = 0
        if sell_count <= 0:
            reasons.append("no recent sells")
    return "; ".join(reasons), not reasons, fee_bps


def _mark_ticker_conflicts(snapshots: list[MarketSnapshot]) -> list[MarketSnapshot]:
    seen: dict[str, set[str]] = {}
    for snapshot in snapshots:
        seen.setdefault(snapshot.ticker, set()).add(snapshot.mint)
    ambiguous = {ticker for ticker, mints in seen.items() if len(mints) > 1}
    marked: list[MarketSnapshot] = []
    for snapshot in snapshots:
        if snapshot.ticker in ambiguous and not snapshot.ticker_conflict:
            marked.append(
                MarketSnapshot(
                    mint=snapshot.mint,
                    ticker=snapshot.ticker,
                    name=snapshot.name,
                    pool_address=snapshot.pool_address,
                    quote_mint=snapshot.quote_mint,
                    quote_depth_sol=snapshot.quote_depth_sol,
                    price_sol=snapshot.price_sol,
                    spread=snapshot.spread,
                    pool_created_at=snapshot.pool_created_at,
                    fetched_at=snapshot.fetched_at,
                    sources=snapshot.sources,
                    can_sell=snapshot.can_sell,
                    freeze_authority_set=snapshot.freeze_authority_set,
                    transfer_fee_bps=snapshot.transfer_fee_bps,
                    sell_note=snapshot.sell_note,
                    ticker_conflict=True,
                    payload_sha256="",
                ).sealed()
            )
        else:
            marked.append(snapshot)
    return marked
