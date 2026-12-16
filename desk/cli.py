"""Command line. STATUS, CANDIDATES, REVIEW, PAUSE, HISTORY, plus record and verify."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from desk.clock import Clock
from desk.config import load_settings
from desk.decimals import D
from desk.errors import (
    AlreadySubmitted,
    ConfigError,
    HardStop,
    InvalidTransition,
    JournalCorrupt,
    NoTrade,
    SeparationOfDuties,
    ToolBroken,
)
from desk.journal import Journal
from desk.market import FixtureFeed, LiveMarket, load_fixture
from desk.rpc import PublicRpc
from desk.service import Desk, format_plan
from desk.states import State

FORBIDDEN_ENV = (
    "SOLANA_PRIVATE_KEY",
    "PRIVATE_KEY",
    "SEED_PHRASE",
    "MNEMONIC",
    "WALLET_KEYPAIR",
    "SECRET_KEY",
)

HELP = """\
six-role Solana desk (watch and plan only; it never signs)

  python -m desk status
  python -m desk candidates
  python -m desk review <id> [--propose SOL]
  python -m desk pause
  python -m desk resume
  python -m desk history
  python -m desk veto <id> <reason>
  python -m desk record <id> <signature>
  python -m desk verify <id>

This is high risk. Defaults cap a ticket at 0.03 SOL. No private keys.
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    leaked = [name for name in FORBIDDEN_ENV if name in os.environ]
    if leaked:
        print(
            "Refusing to start: a forbidden secret variable is set. This desk never reads keys.",
            file=sys.stderr,
        )
        return 4
    if not args or args[0] in {"-h", "--help", "help"}:
        print(HELP)
        return 0
    command = args[0].lower()
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2
    home = Path(os.environ.get("DESK_HOME", "var"))
    try:
        desk, market = build_runtime(settings, home)
    except (ConfigError, JournalCorrupt, ToolBroken, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 4
    try:
        return dispatch(desk, market, command, args[1:])
    except HardStop as exc:
        print(f"hard stop: {exc}", file=sys.stderr)
        return 4
    except NoTrade as exc:
        print(f"no trade: {exc}", file=sys.stderr)
        return 2
    except (InvalidTransition, SeparationOfDuties, AlreadySubmitted) as exc:
        print(str(exc), file=sys.stderr)
        return 2


def build_runtime(settings: object, home: Path) -> tuple[Desk, object]:
    home.mkdir(parents=True, exist_ok=True)
    journal = Journal(home / "journal.jsonl")
    clock = Clock()
    fixture = os.environ.get("DESK_FIXTURE")
    if fixture:
        market: object = FixtureFeed(load_fixture(fixture))
        desk = Desk(settings, journal, clock, rpc=_NullRpc(), refetch=None, halt_path=home / "HALT")
        desk.fixture_mode = True
        return desk, market
    rpc = PublicRpc(settings.SOLANA_RPC_URL)  # type: ignore[attr-defined]
    market = LiveMarket(settings, clock, rpc)  # type: ignore[arg-type]
    desk = Desk(
        settings,  # type: ignore[arg-type]
        journal,
        clock,
        rpc,
        refetch=market.snapshot_for,
        halt_path=home / "HALT",
    )
    return desk, market


def dispatch(desk: Desk, market: object, command: str, args: list[str]) -> int:
    if command == "status":
        print(desk.format_status())
        return 4 if desk.halted else 0
    if command == "history":
        print(desk.format_history())
        return 4 if desk.halted else 0
    if command == "pause":
        desk.pause()
        print("paused: yes")
        return 0
    if command == "resume":
        desk.resume()
        print("paused: no")
        return 0
    if command == "candidates":
        return candidates(desk, market)
    if command == "review":
        return review(desk, args)
    if command == "veto":
        if len(args) < 2:
            print("usage: desk veto <id> <reason>", file=sys.stderr)
            return 2
        plan = desk.veto(args[0], " ".join(args[1:]))
        print(format_plan(plan))
        return 0
    if command == "record":
        if len(args) != 2:
            print("usage: desk record <id> <signature>", file=sys.stderr)
            return 2
        plan = desk.record(args[0], args[1])
        print(format_plan(plan))
        if plan.state == State.CONFIRMED:
            return 0
        if plan.state == State.UNRESOLVED:
            print(f"Do not send again. Read the same signature with: python -m desk verify {plan.id}")
            return 3
        return 2
    if command == "verify":
        if len(args) != 1:
            print("usage: desk verify <id>", file=sys.stderr)
            return 2
        plan = desk.verify(args[0])
        print(format_plan(plan))
        if plan.state == State.CONFIRMED:
            return 0
        if plan.state == State.UNRESOLVED:
            print(f"Still unresolved. Do not send again. python -m desk verify {plan.id}")
            return 3
        return 2
    print(HELP, file=sys.stderr)
    return 2


def candidates(desk: Desk, market: object) -> int:
    try:
        snapshots = market.discover()  # type: ignore[attr-defined]
    except ToolBroken as exc:
        print(f"tool broke: {exc}. no trade.")
        return 3
    problems = getattr(market, "problems", [])
    for problem in problems:
        print(f"tool broke: {problem}. no trade for that mint.")
    if not snapshots and problems:
        return 3
    if not snapshots:
        print("(no candidates)")
        return 0
    for snapshot in snapshots:
        plan = desk.observe(snapshot)
        print(format_plan(plan).splitlines()[0])
    if desk.fixture_mode:
        print("FIXTURE MODE: local snapshots are not live proof. review will not issue a ticket.")
    return 0


def review(desk: Desk, args: list[str]) -> int:
    if not args:
        print("usage: desk review <id> [--propose SOL]", file=sys.stderr)
        return 2
    proposed = None
    plan_id = args[0]
    if "--propose" in args:
        index = args.index("--propose")
        try:
            proposed = D(args[index + 1], name="propose")
        except (IndexError, ConfigError) as exc:
            print(f"propose: {exc}", file=sys.stderr)
            return 2
    plan = desk.review(plan_id, proposed_size=proposed)
    print(format_plan(plan))
    return 0 if plan.state == State.AWAITING_SIGNATURE else 2


class _NullRpc:
    def get_transaction(self, signature: str) -> object:
        raise ToolBroken("no rpc configured")
