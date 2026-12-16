"""Acceptance cases for the six-role desk. All of them stay off the network."""

from __future__ import annotations

import threading
from datetime import timedelta
from decimal import Decimal

import pytest

from desk.errors import (
    AlreadySubmitted,
    HardStop,
    InvalidTransition,
    NoTrade,
    SeparationOfDuties,
    ToolBroken,
)
from desk.journal import Journal
from desk.roles import clamp_size
from desk.service import Actor, Desk
from desk.states import Role, State, assert_transition
from tests.support import MINT_A, MINT_B, SIG, Bundle, make_snapshot, open_ticket

REQUIRED_STATES = {
    "OBSERVED",
    "REVIEWED",
    "VETOED",
    "SIZED",
    "AWAITING_SIGNATURE",
    "SUBMITTING",
    "UNRESOLVED",
    "CONFIRMED",
    "REJECTED",
    "EXPIRED",
}


def test_state_catalog_and_illegal_moves():
    assert {state.value for state in State} == REQUIRED_STATES
    with pytest.raises(InvalidTransition):
        assert_transition(State.UNRESOLVED, State.SUBMITTING, Role.EXECUTOR)
    with pytest.raises(InvalidTransition):
        assert_transition(State.OBSERVED, State.CONFIRMED, Role.EXECUTOR)
    with pytest.raises(InvalidTransition):
        assert_transition(State.OBSERVED, State.AWAITING_SIGNATURE, Role.SCOUT)
    with pytest.raises(InvalidTransition):
        assert_transition(State.SUBMITTING, State.CONFIRMED, Role.SYSTEM)


def test_copied_ticker_on_the_wrong_mint(tmp_path):
    bundle = Bundle(tmp_path, pins=(("BONK", MINT_A),))
    snap = bundle.see(ticker="bonk", mint=MINT_B)
    plan = bundle.desk.observe(snap)
    assert plan.state == State.REJECTED
    assert plan.reasons[0] == "ticker_mint_mismatch"
    assert plan.ticket is None
    assert plan.state != State.AWAITING_SIGNATURE


def test_thin_pool(tmp_path):
    bundle = Bundle(tmp_path)
    plan = bundle.desk.observe(bundle.see(quote_depth_sol=Decimal("9")))
    assert plan.state == State.REJECTED
    assert plan.reasons[0] == "thin_pool"
    assert plan.ticket is None


def test_stale_quote(tmp_path):
    bundle = Bundle(tmp_path)
    stale = bundle.see(fetched_at=bundle.clock.now() - timedelta(seconds=bundle.settings.MAX_QUOTE_AGE + 5))
    plan = bundle.desk.observe(stale)
    assert plan.state == State.REJECTED
    assert "stale_quote" in plan.reasons
    assert plan.ticket is None

    fresh = bundle.see()
    opened = bundle.desk.observe(fresh)
    assert opened.state == State.OBSERVED
    aged = fresh.refreshed(bundle.clock.now() - timedelta(seconds=90))
    bundle.desk.refetch = lambda mint: aged
    reviewed = bundle.desk.review(opened.id, proposed_size=Decimal("1"))
    assert reviewed.state == State.REJECTED
    assert "stale_quote" in reviewed.reasons
    assert reviewed.ticket is None


def test_blocked_exit(tmp_path):
    bundle = Bundle(tmp_path)
    plan = bundle.desk.observe(
        bundle.see(can_sell=False, freeze_authority_set=True, sell_note="freeze authority set")
    )
    assert plan.state == State.REJECTED
    assert plan.reasons[0] == "blocked_exit"
    assert plan.ticket is None


def test_duplicate_signal(tmp_path):
    bundle = Bundle(tmp_path)
    first = bundle.desk.observe(bundle.see())
    second = bundle.desk.observe(bundle.see())
    assert first.state == State.OBSERVED
    assert second.state == State.REJECTED
    assert second.reasons[0] == "duplicate_signal"
    assert second.ticket is None
    assert first.state == State.OBSERVED


def test_veto_stops_the_plan(tmp_path):
    bundle = Bundle(tmp_path)
    plan = bundle.desk.observe(bundle.see())
    vetoed = bundle.desk.veto(plan.id, "exit is fantasy and the pool can be pulled")
    assert vetoed.state == State.VETOED
    assert vetoed.ticket is None
    with pytest.raises(NoTrade):
        bundle.desk.review(plan.id)
    assert bundle.desk.get(plan.id).state == State.VETOED


def test_risk_can_only_lower_size(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle, Decimal("1"))
    assert plan.state == State.AWAITING_SIGNATURE
    assert plan.proposed_size_sol == Decimal("1")
    assert plan.size_sol == Decimal("0.03")
    assert plan.size_reduced is True
    assert plan.size_sol < plan.proposed_size_sol
    assert plan.size_sol <= bundle.settings.MAX_ORDER_DEBIT
    assert plan.stop_loss_sol == plan.size_sol
    assert plan.limiting_cap == "max_order_debit"
    assert plan.ticket is not None
    assert plan.ticket.sol_amount == plan.size_sol
    assert plan.ticket.side == "buy"
    assert plan.ticket.slippage_bps == bundle.settings.MAX_SLIPPAGE_BPS
    assert plan.ticket.url == f"https://pump.fun/coin/{plan.mint}"
    assert "?" not in plan.ticket.url and "#" not in plan.ticket.url

    snap = make_snapshot(bundle.clock)
    kept = clamp_size(
        Decimal("0.01"),
        bundle.settings,
        snap,
        remaining_daily=Decimal("5"),
        remaining_exposure=Decimal("5"),
    )
    assert kept.size == Decimal("0.01")
    assert kept.reduced is False
    with pytest.raises(NoTrade):
        clamp_size(
            Decimal("0"),
            bundle.settings,
            snap,
            remaining_daily=Decimal("5"),
            remaining_exposure=Decimal("5"),
        )


def test_expired_approval_does_not_submit(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    bundle.clock.advance(bundle.settings.APPROVAL_TTL_SECONDS + 1)
    with pytest.raises(NoTrade, match="expired"):
        bundle.desk.record(plan.id, SIG)
    assert bundle.desk.get(plan.id).state == State.EXPIRED
    assert bundle.rpc.calls == 0
    assert bundle.desk.get(plan.id).submit_count == 0


def test_concurrent_submits_only_one_goes_through(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def attempt() -> None:
        barrier.wait()
        try:
            result = bundle.desk.record(plan.id, SIG)
            outcomes.append(result.state.value)
        except AlreadySubmitted:
            outcomes.append("duplicate")
        except Exception as exc:  # pragma: no cover - failure detail
            outcomes.append(type(exc).__name__)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert sorted(outcomes) == ["CONFIRMED", "duplicate"]
    saved = bundle.desk.get(plan.id)
    assert saved.submit_count == 1
    assert saved.signature == SIG
    submits = [event for event in bundle.journal.read() if event.get("to") == "SUBMITTING"]
    assert len(submits) == 1
    assert bundle.rpc.calls == 1


def test_lost_response_is_unresolved_and_never_double_submits(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    bundle.rpc.mode = "timeout"
    unresolved = bundle.desk.record(plan.id, SIG)
    assert unresolved.state == State.UNRESOLVED
    assert unresolved.submit_count == 1
    assert bundle.rpc.calls == 1
    with pytest.raises(AlreadySubmitted):
        bundle.desk.record(plan.id, SIG)
    assert bundle.rpc.calls == 1
    assert bundle.desk.get(plan.id).state == State.UNRESOLVED
    bundle.rpc.mode = "ok"
    confirmed = bundle.desk.verify(plan.id)
    assert confirmed.state == State.CONFIRMED
    assert confirmed.submit_count == 1
    assert bundle.rpc.calls == 2
    forwards = [
        event
        for event in bundle.journal.read()
        if event.get("from") == "UNRESOLVED" and event.get("to") == "SUBMITTING"
    ]
    assert forwards == []
    assert len([event for event in bundle.journal.read() if event.get("to") == "SUBMITTING"]) == 1


def test_journal_write_failure_is_a_hard_stop(tmp_path):
    bundle = Bundle(tmp_path)

    def boom(event: dict) -> dict:
        raise OSError("disk full")

    bundle.desk.journal.append = boom  # type: ignore[method-assign]
    with pytest.raises(HardStop, match="journal write failure"):
        bundle.desk.observe(bundle.see())
    assert bundle.desk.halted
    assert bundle.desk.plans == {}
    with pytest.raises(HardStop):
        bundle.desk.observe(bundle.see())
    assert (tmp_path / "HALT").exists()
    restarted = Desk(
        bundle.settings,
        Journal(bundle.journal.path),
        bundle.clock,
        bundle.rpc,
        refetch=bundle.desk.refetch,
        halt_path=tmp_path / "HALT",
    )
    assert restarted.halted
    with pytest.raises(HardStop):
        restarted.observe(bundle.see())


def test_spotter_cannot_approve(tmp_path):
    bundle = Bundle(tmp_path)
    plan = bundle.desk.observe(bundle.see(), actor=Actor(Role.SCOUT, "alice"))
    with pytest.raises(SeparationOfDuties):
        bundle.desk.review(plan.id, actors={Role.RISK: Actor(Role.RISK, "alice")})
    saved = bundle.desk.get(plan.id)
    assert saved.state == State.OBSERVED
    assert saved.ticket is None


def test_broken_tool_does_not_ticket(tmp_path):
    bundle = Bundle(tmp_path)
    plan = bundle.desk.observe(bundle.see())

    def down(mint: str):
        raise ToolBroken("dexscreener down")

    bundle.desk.refetch = down
    reviewed = bundle.desk.review(plan.id)
    assert reviewed.state == State.REJECTED
    assert "tool_broken" in reviewed.reasons
    assert reviewed.ticket is None


def test_empty_allowlist_cannot_ticket(tmp_path):
    bundle = Bundle(tmp_path, allow=())
    plan = bundle.desk.observe(bundle.see())
    reviewed = bundle.desk.review(plan.id, proposed_size=Decimal("0.03"))
    assert reviewed.state == State.REJECTED
    assert "pool_not_allowlisted" in reviewed.reasons
    assert reviewed.ticket is None


def test_human_signature_is_confirmed_read_only(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    assert plan.state == State.AWAITING_SIGNATURE
    confirmed = bundle.desk.record(plan.id, SIG)
    assert confirmed.state == State.CONFIRMED
    assert confirmed.confirmed_slot == 9
    assert confirmed.submit_count == 1
    assert "invalidation:" in plan.thesis.invalidation or plan.thesis.invalidation
    assert f"https://pump.fun/coin/{plan.mint}" in plan.thesis.exit_plan
    reloaded = Desk(
        bundle.settings,
        Journal(bundle.journal.path),
        bundle.clock,
        bundle.rpc,
        refetch=bundle.desk.refetch,
        halt_path=tmp_path / "HALT",
    )
    again = reloaded.get(plan.id)
    assert again.state == State.CONFIRMED
    assert again.ticket is not None
    assert again.ticket.url == plan.ticket.url
    assert again.submit_count == 1


def test_secret_like_input_is_refused_without_echo(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    phrase = "abandon ability able about above absent absorb abstract absurd abuse access accident"
    with pytest.raises(NoTrade, match="secret-like") as caught:
        bundle.desk.record(plan.id, phrase)
    assert "abandon" not in str(caught.value)
    assert bundle.desk.get(plan.id).state == State.AWAITING_SIGNATURE
    assert bundle.rpc.calls == 0


def test_wrong_mint_signature_is_rejected(tmp_path):
    bundle = Bundle(tmp_path)
    plan = open_ticket(bundle)
    bundle.rpc.mode = "wrong"
    result = bundle.desk.record(plan.id, SIG)
    assert result.state == State.REJECTED
    assert "signature_mint_mismatch" in result.reasons
    assert result.submit_count == 1


def test_tampered_journal_halts(tmp_path):
    bundle = Bundle(tmp_path)
    bundle.desk.observe(bundle.see())
    path = bundle.journal.path
    raw = bytearray(path.read_bytes())
    raw[20] = ord("A") if raw[20] != ord("A") else ord("B")
    path.write_bytes(raw)
    loaded = Journal(path)
    assert loaded.corrupt
    restarted = Desk(
        bundle.settings,
        loaded,
        bundle.clock,
        bundle.rpc,
        refetch=bundle.desk.refetch,
        halt_path=tmp_path / "HALT",
    )
    assert restarted.halted
    with pytest.raises(HardStop):
        restarted.observe(bundle.see())


def test_pause_blocks_new_plans(tmp_path):
    bundle = Bundle(tmp_path)
    bundle.desk.pause()
    with pytest.raises(NoTrade, match="paused"):
        bundle.desk.observe(bundle.see())
    bundle.desk.resume()
    plan = bundle.desk.observe(bundle.see())
    assert plan.state == State.OBSERVED
