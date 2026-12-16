"""Parsers for the public payloads. No network."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from desk.config import WSOL_MINT, Settings
from desk.errors import ToolBroken
from desk.market import build_snapshot, parse_time
from desk.rpc import parse_freeze_authority, parse_transaction
from tests.support import MINT_A, MINT_B, POOL, SIG


def _pump(**overrides) -> dict:
    body = {
        "mint": MINT_A,
        "symbol": "GOOD",
        "name": "Good Coin",
        "initialized": True,
        "is_banned": False,
        "nsfw": False,
        "hidden": False,
        "price_usd": "1",
        "canonical_pool_liquidity_usd": "5000",
        "pool_address": POOL,
        "quote_mint": "11111111111111111111111111111111",
        "transfer_fee_bps": 0,
        "transfer_hook_program": "",
        "security_verdict": {"verdict": "allow"},
    }
    body.update(overrides)
    return body


def _pair(**overrides) -> dict:
    body = {
        "chainId": "solana",
        "pairAddress": POOL,
        "baseToken": {"address": MINT_A, "symbol": "GOOD"},
        "quoteToken": {"address": WSOL_MINT, "symbol": "SOL"},
        "priceUsd": "1",
        "priceNative": "0.02",
        "liquidity": {"quote": "100", "usd": "5000"},
        "pairCreatedAt": 1_700_000_000_000,
        "txns": {"h1": {"buys": 12, "sells": 9}},
    }
    body.update(overrides)
    return body


def _build(**pump_kw):
    return build_snapshot(
        pump=_pump(**pump_kw),
        pairs=[_pair()],
        mint=MINT_A,
        freeze_authority_set=False,
        fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        quote_mints=Settings().accepted_quote_mints(),
    )


def test_build_snapshot_seals_a_sol_pool():
    snap = _build()
    assert snap.mint == MINT_A
    assert snap.ticker == "GOOD"
    assert snap.pool_address == POOL
    assert snap.quote_depth_sol == Decimal("100.000000000")
    assert snap.can_sell is True
    assert snap.payload_sha256
    assert "pump.fun" in snap.sources and "dexscreener" in snap.sources


def test_symbol_mismatch_is_a_broken_tool():
    with pytest.raises(ToolBroken, match="ticker mismatch"):
        build_snapshot(
            pump=_pump(symbol="EVIL"),
            pairs=[_pair()],
            mint=MINT_A,
            freeze_authority_set=False,
            fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
            quote_mints=Settings().accepted_quote_mints(),
        )


def test_wrong_mint_pair_is_ignored():
    foreign = _pair()
    foreign["baseToken"] = {"address": MINT_B, "symbol": "GOOD"}
    foreign["pairAddress"] = MINT_B
    with pytest.raises(ToolBroken, match="no SOL pair"):
        build_snapshot(
            pump=_pump(),
            pairs=[foreign],
            mint=MINT_A,
            freeze_authority_set=False,
            fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
            quote_mints=Settings().accepted_quote_mints(),
        )


def test_depth_disagreement_is_a_broken_tool():
    thin = _pair()
    thin["liquidity"] = {"quote": "10", "usd": "500"}
    with pytest.raises(ToolBroken, match="depth"):
        build_snapshot(
            pump=_pump(),
            pairs=[thin],
            mint=MINT_A,
            freeze_authority_set=False,
            fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
            quote_mints=Settings().accepted_quote_mints(),
        )


def test_freeze_authority_blocks_the_exit():
    snap = build_snapshot(
        pump=_pump(),
        pairs=[_pair()],
        mint=MINT_A,
        freeze_authority_set=True,
        fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        quote_mints=Settings().accepted_quote_mints(),
    )
    assert snap.can_sell is False
    assert "freeze authority" in snap.sell_note


def test_no_recent_sells_blocks_the_exit():
    quiet = _pair()
    quiet["txns"] = {"h1": {"buys": 40, "sells": 0}}
    snap = build_snapshot(
        pump=_pump(),
        pairs=[quiet],
        mint=MINT_A,
        freeze_authority_set=False,
        fetched_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        quote_mints=Settings().accepted_quote_mints(),
    )
    assert snap.can_sell is False
    assert "no recent sells" in snap.sell_note


def test_parse_time_accepts_milliseconds():
    assert parse_time(1_700_000_000_000) == datetime.fromtimestamp(1_700_000_000, tz=timezone.utc)


def test_parse_transaction_requires_the_mint_and_a_clean_error():
    body = {
        "jsonrpc": "2.0",
        "result": {
            "slot": 3,
            "transaction": {"signatures": [SIG], "message": {"accountKeys": [MINT_A]}},
            "meta": {
                "err": None,
                "preTokenBalances": [{"mint": MINT_A}],
                "postTokenBalances": [],
            },
        },
    }
    view = parse_transaction(body, SIG)
    assert view.found is True
    assert view.err is None
    assert MINT_A in view.token_mints
    missing = dict(body)
    missing["result"] = None
    assert parse_transaction(missing, SIG).found is False


def test_parse_freeze_authority():
    clear = {
        "result": {
            "value": {
                "data": {
                    "parsed": {
                        "type": "mint",
                        "info": {"freezeAuthority": None, "decimals": 6, "extensions": []},
                    }
                }
            }
        }
    }
    frozen = {
        "result": {
            "value": {
                "data": {
                    "parsed": {
                        "type": "mint",
                        "info": {"freezeAuthority": MINT_B, "extensions": []},
                    }
                }
            }
        }
    }
    assert parse_freeze_authority(clear) is False
    assert parse_freeze_authority(frozen) is True
    with pytest.raises(ToolBroken):
        parse_freeze_authority({"result": {"value": None}})
