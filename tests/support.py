"""Shared fixtures. Snapshots are sealed quotes, not live orders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from desk.clock import ManualClock
from desk.config import WSOL_MINT, Settings
from desk.errors import ToolBroken, TransportError
from desk.journal import Journal
from desk.models import MarketSnapshot
from desk.rpc import TxView
from desk.service import Desk

MINT_A = "CZ7osPXRUEBYnCH7EbHtoWe8RZ6orXCUJNre63r93LFZ"
MINT_B = "DJdPLGvVBcaJ23FgUwuxWXhPBnYJyRRAbET12NheZVZ"
POOL = "8bFFBBmyKHX8srkPLQTciFLn2tkJX9Cad2AzM7ePQyEW"
SIG = "2H9CHTNJGBHzWviyWUaoPxFB9gWFDoad7UHXyHUFfhwxHYMkVv5g4jxoWzBC9VQWddTGXHC1xTquWoH2Myj4gCWM"


class FakeRpc:
    def __init__(self) -> None:
        self.calls = 0
        self.mode = "ok"
        self.mint = ""

    def get_transaction(self, signature: str) -> TxView:
        self.calls += 1
        if self.mode == "timeout":
            raise TransportError("timeout")
        if self.mode == "missing":
            return TxView(False, None, frozenset(), frozenset(), None)
        if self.mode == "fail":
            return TxView(True, {"InstructionError": [0, "Custom"]}, frozenset(), frozenset({self.mint}), 1)
        if self.mode == "wrong":
            return TxView(True, None, frozenset(), frozenset({WSOL_MINT}), 1)
        return TxView(True, None, frozenset({self.mint}), frozenset({self.mint}), 9)


class Bundle:
    def __init__(self, tmp_path, allow=None, pins=(), **settings_kw) -> None:
        self.clock = ManualClock(datetime(2026, 12, 16, tzinfo=timezone.utc))
        allowlist = (POOL,) if allow is None else tuple(allow)
        self.settings = Settings(
            POOL_ALLOWLIST=allowlist,
            TICKER_PINS=tuple(pins),
            **settings_kw,
        )
        self.journal = Journal(tmp_path / "journal.jsonl")
        self.rpc = FakeRpc()
        self.box: dict[str, MarketSnapshot | None] = {"snap": None}
        clock = self.clock
        box = self.box

        def refetch(mint: str) -> MarketSnapshot:
            snap = box["snap"]
            if snap is None or snap.mint != mint:
                raise ToolBroken("no fresh quote")
            return snap.refreshed(clock.now())

        self.desk = Desk(
            self.settings,
            self.journal,
            self.clock,
            self.rpc,
            refetch=refetch,
            halt_path=tmp_path / "HALT",
        )

    def see(self, **overrides) -> MarketSnapshot:
        snap = make_snapshot(self.clock, **overrides)
        self.box["snap"] = snap
        return snap


def make_snapshot(clock: ManualClock, **overrides) -> MarketSnapshot:
    now = clock.now()
    raw: dict[str, object] = {
        "mint": MINT_A,
        "ticker": "GOOD",
        "name": "Good Coin",
        "pool_address": POOL,
        "quote_mint": WSOL_MINT,
        "quote_depth_sol": Decimal("100"),
        "price_sol": Decimal("0.02"),
        "spread": Decimal("0.01"),
        "pool_created_at": now - timedelta(hours=48),
        "fetched_at": now,
        "sources": ("pump.fun", "dexscreener"),
        "can_sell": True,
        "freeze_authority_set": False,
        "transfer_fee_bps": 0,
        "sell_note": "",
        "ticker_conflict": False,
        "payload_sha256": "",
    }
    raw.update(overrides)
    raw["payload_sha256"] = ""
    return MarketSnapshot(**raw).sealed()  # type: ignore[arg-type]


def open_ticket(bundle: Bundle, proposed: Decimal = Decimal("1")):
    snap = bundle.see()
    plan = bundle.desk.observe(snap)
    assert plan.state.value == "OBSERVED"
    plan = bundle.desk.review(plan.id, proposed_size=proposed)
    bundle.rpc.mint = plan.mint
    return plan
