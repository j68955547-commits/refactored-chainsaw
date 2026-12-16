"""Desk orchestrator. Roles stay separated, and every move is journaled first."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from desk.base58 import is_signature
from desk.checks import CheckFailure, evaluate, sort_failures
from desk.clock import Clock
from desk.config import Settings
from desk.decimals import D, dec_str, q9
from desk.errors import (
    AlreadySubmitted,
    HardStop,
    InvalidTransition,
    JournalCorrupt,
    NoTrade,
    SeparationOfDuties,
    ToolBroken,
    TransportError,
)
from desk.journal import Journal
from desk.models import (
    MarketSnapshot,
    Plan,
    Thesis,
    Ticket,
    compute_hash,
    snapshot_from_dict,
    snapshot_to_dict,
)
from desk.roles import build_ticket, challenge_thesis, clamp_size, order_url, write_thesis
from desk.rpc import TxView
from desk.states import (
    APPROVING,
    AT_RISK_STATES,
    OPEN_STATES,
    Role,
    State,
    assert_transition,
)


@dataclass(frozen=True)
class Actor:
    role: Role
    actor_id: str


def default_actors() -> dict[Role, Actor]:
    return {
        Role.SCOUT: Actor(Role.SCOUT, "role-scout"),
        Role.ANALYST: Actor(Role.ANALYST, "role-analyst"),
        Role.SKEPTIC: Actor(Role.SKEPTIC, "role-skeptic"),
        Role.RISK: Actor(Role.RISK, "role-risk"),
        Role.EXECUTOR: Actor(Role.EXECUTOR, "role-executor"),
        Role.LOGGER: Actor(Role.LOGGER, "role-logger"),
        Role.SYSTEM: Actor(Role.SYSTEM, "role-system"),
    }


class Desk:
    def __init__(
        self,
        settings: Settings,
        journal: Journal,
        clock: Clock,
        rpc: object,
        refetch: object | None = None,
        halt_path: object | None = None,
    ) -> None:
        from pathlib import Path

        self.settings = settings
        self.journal = journal
        self.clock = clock
        self.rpc = rpc
        self.refetch = refetch
        self.halt_path = Path(halt_path) if halt_path is not None else journal.path.parent / "HALT"
        self.halted = False
        self.halt_reason = ""
        self.paused = False
        self.fixture_mode = False
        self.plans: dict[str, Plan] = {}
        self.actors = default_actors()
        self._lock = threading.RLock()
        if self.journal.corrupt:
            self._mark_halt(self.journal.corrupt)
            return
        if self.halt_path.exists():
            reason = self.halt_path.read_text(encoding="utf-8").strip() or "halted"
            self.halted = True
            self.halt_reason = reason
        try:
            self._replay(self.journal.read())
        except (JournalCorrupt, ValueError, KeyError, InvalidTransition) as exc:
            self.plans = {}
            self._mark_halt(f"journal unreadable: {exc}")

    def observe(self, snapshot: object, actor: Actor | None = None) -> Plan:
        if not isinstance(snapshot, MarketSnapshot):
            raise NoTrade("quote is not a snapshot")
        if compute_hash(snapshot) != snapshot.payload_sha256:
            raise NoTrade("quote has no proof hash")
        actor = actor or self.actors[Role.SCOUT]
        with self._lock:
            self._require_trading()
            if actor.role != Role.SCOUT:
                raise SeparationOfDuties("only the scout can spot")
            failures = evaluate(
                snapshot,
                self.settings,
                now=self.clock.now(),
                size=self.settings.MAX_ORDER_DEBIT,
            )
            if any(plan.mint == snapshot.mint and plan.state in OPEN_STATES for plan in self.plans.values()):
                failures.append(CheckFailure("duplicate_signal", snapshot.mint))
            open_count = sum(1 for plan in self.plans.values() if plan.state in OPEN_STATES)
            if open_count >= self.settings.MAX_OPEN_PLANS:
                failures.append(CheckFailure("max_open_plans", str(open_count)))
            failures = sort_failures(failures)
            plan_id = "plan_" + uuid.uuid4().hex[:12]
            now = self.clock.now().isoformat()
            self._commit(
                {
                    "type": "plan_created",
                    "ts": now,
                    "plan_id": plan_id,
                    "actor_role": actor.role.value,
                    "actor_id": actor.actor_id,
                    "reason": "observed",
                    "data": {"snapshot": snapshot_to_dict(snapshot), "created_at": now},
                }
            )
            plan = self.plans[plan_id]
            if failures:
                self._to(
                    plan,
                    State.REJECTED,
                    actor,
                    failures[0].code,
                    data={
                        "reasons": [item.code for item in failures],
                        "detail": "; ".join(item.detail for item in failures),
                    },
                )
            return plan

    def review(
        self,
        plan_id: str,
        proposed_size: Decimal | None = None,
        actors: dict[Role, Actor] | None = None,
    ) -> Plan:
        with self._lock:
            self._require_trading()
            if self.fixture_mode:
                raise NoTrade("fixture mode cannot issue an order ticket")
            self._expire_all()
            plan = self._require_plan(plan_id)
            if plan.state != State.OBSERVED:
                raise NoTrade(f"review requires OBSERVED, found {plan.state.value}")
            crew = self._crew(actors)
            self._assert_crew(plan, crew)
            mint = plan.mint
            pool = plan.snapshot.pool_address
            ticker = plan.ticker
            proposed = q9(proposed_size if proposed_size is not None else self.settings.MAX_ORDER_DEBIT)
        try:
            fresh = self._fresh(mint, pool, ticker)
        except ToolBroken as exc:
            with self._lock:
                plan = self._require_plan(plan_id)
                if plan.state == State.OBSERVED:
                    self._reject(plan, "tool_broken", str(exc))
                return self._require_plan(plan_id)
        with self._lock:
            plan = self._require_plan(plan_id)
            if plan.state != State.OBSERVED:
                raise NoTrade(f"review requires OBSERVED, found {plan.state.value}")
            failures = evaluate(
                fresh,
                self.settings,
                now=self.clock.now(),
                size=self.settings.MAX_ORDER_DEBIT,
            )
            if not self.settings.pool_allowed(fresh.pool_address):
                failures.append(CheckFailure("pool_not_allowlisted", fresh.pool_address or "empty allowlist"))
            failures = sort_failures(failures)
            if failures:
                self._reject(plan, failures[0].code, "; ".join(item.detail for item in failures), failures, fresh)
                return plan
            thesis = write_thesis(fresh, self.settings, proposed)
            challenge = challenge_thesis(fresh, thesis)
            if not challenge.ok:
                self._to(
                    plan,
                    State.VETOED,
                    crew[Role.SKEPTIC],
                    "veto",
                    data={"reasons": ["veto"], "detail": "; ".join(challenge.reasons)},
                )
                return plan
            self._to(
                plan,
                State.REVIEWED,
                crew[Role.ANALYST],
                "thesis",
                data={"thesis": thesis.to_dict(), "snapshot": snapshot_to_dict(fresh)},
            )
            self._commit(
                {
                    "type": "challenge_pass",
                    "ts": self.clock.now().isoformat(),
                    "plan_id": plan.id,
                    "actor_role": crew[Role.SKEPTIC].role.value,
                    "actor_id": crew[Role.SKEPTIC].actor_id,
                    "reason": "passed",
                    "data": {},
                }
            )
            decision = clamp_size(
                proposed,
                self.settings,
                fresh,
                remaining_daily=self.settings.DAILY_LOSS_LIMIT - self._used(exclude=plan.id),
                remaining_exposure=self.settings.MAX_TOKEN_EXPOSURE - self._used(mint=plan.mint, exclude=plan.id),
            )
            if decision.size <= 0 or decision.size > decision.proposed or decision.size > self.settings.MAX_ORDER_DEBIT:
                self._reject(plan, "daily_loss_limit", decision.limiting)
                return plan
            self._to(
                plan,
                State.SIZED,
                crew[Role.RISK],
                "sized",
                data={
                    "proposed": dec_str(decision.proposed),
                    "size": dec_str(decision.size),
                    "stop_loss": dec_str(decision.stop_loss),
                    "limiting": decision.limiting,
                    "reduced": decision.reduced,
                },
            )
            ticket = build_ticket(
                mint=fresh.mint,
                sol_amount=decision.size,
                slippage_bps=self.settings.MAX_SLIPPAGE_BPS,
                now=self.clock.now(),
                ttl_seconds=self.settings.APPROVAL_TTL_SECONDS,
            )
            self._to(
                plan,
                State.AWAITING_SIGNATURE,
                crew[Role.EXECUTOR],
                "ticket",
                data={"ticket": ticket.to_dict()},
            )
            return plan

    def veto(self, plan_id: str, reason: str, actor: Actor | None = None) -> Plan:
        actor = actor or self.actors[Role.SKEPTIC]
        text = reason.strip()
        if not text:
            raise NoTrade("a veto needs a reason")
        with self._lock:
            self._require_not_halted()
            if actor.role != Role.SKEPTIC:
                raise SeparationOfDuties("only the skeptic can veto")
            plan = self._require_plan(plan_id)
            if actor.actor_id == plan.spotted_by:
                raise SeparationOfDuties("spotter cannot veto or approve")
            self._to(
                plan,
                State.VETOED,
                actor,
                "veto",
                data={"reasons": ["veto"], "detail": text},
            )
            return plan

    def record(self, plan_id: str, signature: str) -> Plan:
        signature = clean_signature(signature)
        with self._lock:
            self._require_not_halted()
            plan = self._expire_one(self._require_plan(plan_id))
            self._assert_single_submit(plan)
            if plan.state == State.EXPIRED:
                raise NoTrade("approval expired")
            if plan.state != State.AWAITING_SIGNATURE:
                raise NoTrade(f"record requires AWAITING_SIGNATURE, found {plan.state.value}")
            mint = plan.mint
            pool = plan.snapshot.pool_address
            ticker = plan.ticker
            size = plan.size_sol or Decimal(0)
        try:
            fresh = self._fresh(mint, pool, ticker)
        except ToolBroken as exc:
            with self._lock:
                plan = self._require_plan(plan_id)
                if plan.state == State.AWAITING_SIGNATURE and plan.submit_count == 0:
                    self._reject(plan, "tool_broken", str(exc))
                return self._require_plan(plan_id)
        with self._lock:
            plan = self._expire_one(self._require_plan(plan_id))
            if plan.submit_count >= 1 or plan.signature or plan.state != State.AWAITING_SIGNATURE:
                if plan.state == State.EXPIRED:
                    raise NoTrade("approval expired")
                raise AlreadySubmitted(plan.state.value)
            failures = evaluate(fresh, self.settings, now=self.clock.now(), size=size)
            if failures or not self.settings.pool_allowed(fresh.pool_address):
                if not self.settings.pool_allowed(fresh.pool_address):
                    failures.append(CheckFailure("pool_not_allowlisted", fresh.pool_address))
                failures = sort_failures(failures)
                self._reject(plan, failures[0].code, failures[0].detail, failures, fresh)
                raise NoTrade(failures[0].code)
            self._to(
                plan,
                State.SUBMITTING,
                self.actors[Role.EXECUTOR],
                "submit",
                data={"signature": signature},
            )
        try:
            view = self.rpc.get_transaction(signature)  # type: ignore[attr-defined]
        except TransportError as exc:
            with self._lock:
                plan = self._require_plan(plan_id)
                if plan.state == State.SUBMITTING:
                    self._to(
                        plan,
                        State.UNRESOLVED,
                        self.actors[Role.EXECUTOR],
                        "lost_response",
                        data={"reasons": ["lost_response"], "detail": str(exc)[:200]},
                    )
                return self._require_plan(plan_id)
        with self._lock:
            return self._apply_tx_view(plan_id, view)

    def verify(self, plan_id: str) -> Plan:
        with self._lock:
            self._require_not_halted()
            plan = self._require_plan(plan_id)
            if plan.state == State.CONFIRMED:
                return plan
            if plan.state not in {State.SUBMITTING, State.UNRESOLVED}:
                raise NoTrade(f"verify requires SUBMITTING or UNRESOLVED, found {plan.state.value}")
            if plan.submit_count != 1 or not plan.signature:
                raise NoTrade("there is no single recorded signature to read")
            signature = plan.signature
        try:
            view = self.rpc.get_transaction(signature)  # type: ignore[attr-defined]
        except TransportError as exc:
            with self._lock:
                plan = self._require_plan(plan_id)
                if plan.state == State.SUBMITTING:
                    self._to(
                        plan,
                        State.UNRESOLVED,
                        self.actors[Role.EXECUTOR],
                        "lost_response",
                        data={"reasons": ["lost_response"], "detail": str(exc)[:200]},
                    )
                return self._require_plan(plan_id)
        with self._lock:
            return self._apply_tx_view(plan_id, view)

    def pause(self) -> None:
        with self._lock:
            self._require_not_halted()
            if self.paused:
                return
            self._commit(self._control_event("pause"))

    def resume(self) -> None:
        with self._lock:
            if self.halted:
                raise HardStop(self.halt_reason or "halted")
            if not self.paused:
                return
            self._commit(self._control_event("resume"))

    def get(self, plan_id: str) -> Plan:
        with self._lock:
            return self._require_plan(plan_id)

    def format_status(self) -> str:
        with self._lock:
            if not self.halted and not self.journal.corrupt:
                try:
                    self._expire_all()
                except HardStop:
                    pass
            open_count = sum(1 for plan in self.plans.values() if plan.state in OPEN_STATES)
            lines = [
                "level: WATCH",
                f"halted: {'yes' if self.halted else 'no'}",
                f"paused: {'yes' if self.paused else 'no'}",
            ]
            if self.halt_reason:
                lines.append(f"halt_reason: {self.halt_reason}")
            lines.extend(
                [
                    f"open_plans: {open_count}/{self.settings.MAX_OPEN_PLANS}",
                    f"daily_at_risk_sol: {dec_str(self._used())}",
                    f"daily_loss_limit_sol: {dec_str(self.settings.DAILY_LOSS_LIMIT)}",
                    f"max_order_debit_sol: {dec_str(self.settings.MAX_ORDER_DEBIT)}",
                    f"report_channel: {self.settings.REPORT_CHANNEL}",
                    "plans:",
                ]
            )
            if not self.plans:
                lines.append("  (none)")
            for plan in self.plans.values():
                extra = ",".join(plan.reasons)
                lines.append(f"  {plan.id} {plan.state.value} {plan.ticker} {plan.mint} {extra}".rstrip())
            return "\n".join(lines)

    def format_history(self) -> str:
        try:
            events = self.journal.read()
        except JournalCorrupt as exc:
            return f"journal unreadable: {exc}"
        if not events:
            return "(empty)"
        lines = []
        for event in events:
            lines.append(
                f"{int(event['seq']):04d} {event.get('ts', '')} {event.get('type', '')} "
                f"{event.get('plan_id', '')} {event.get('from', '')} {event.get('to', '')} "
                f"{event.get('actor_role', '')} {event.get('reason', '')}"
            )
        return "\n".join(lines)

    def _fresh(self, mint: str, pool: str, ticker: str):
        if self.refetch is None:
            raise ToolBroken("no live quote source")
        try:
            fresh = self.refetch(mint)  # type: ignore[operator]
        except ToolBroken:
            raise
        except Exception as exc:
            raise ToolBroken("quote source failed") from exc
        if not isinstance(fresh, MarketSnapshot):
            raise ToolBroken("quote source returned no snapshot")
        if fresh.mint != mint or fresh.pool_address != pool or fresh.ticker != ticker:
            raise ToolBroken("refetch does not match the spotted mint")
        if compute_hash(fresh) != fresh.payload_sha256:
            raise ToolBroken("refetch quote has no proof hash")
        return fresh

    def _apply_tx_view(self, plan_id: str, view: TxView) -> Plan:
        plan = self._require_plan(plan_id)
        if plan.state == State.CONFIRMED:
            return plan
        if plan.state not in {State.SUBMITTING, State.UNRESOLVED}:
            return plan
        actor = self.actors[Role.EXECUTOR]
        if not view.found:
            return plan
        if view.err is not None:
            self._to(
                plan,
                State.REJECTED,
                actor,
                "tx_failed",
                data={"reasons": ["tx_failed"], "detail": "transaction failed on chain"},
            )
            return plan
        if plan.mint not in view.accounts and plan.mint not in view.token_mints:
            self._to(
                plan,
                State.REJECTED,
                actor,
                "signature_mint_mismatch",
                data={
                    "reasons": ["signature_mint_mismatch"],
                    "detail": "transaction does not include the mint",
                },
            )
            return plan
        if plan.submit_count != 1 or not plan.signature:
            raise NoTrade("confirm requires a single recorded signature")
        slot = view.slot if view.slot is not None else 0
        self._to(plan, State.CONFIRMED, actor, "confirmed", data={"slot": slot})
        return plan

    def _reject(
        self,
        plan: Plan,
        code: str,
        detail: str,
        failures: list[CheckFailure] | None = None,
        snapshot: object | None = None,
    ) -> None:
        data: dict[str, object] = {
            "reasons": [item.code for item in failures] if failures else [code],
            "detail": detail,
        }
        if snapshot is not None:
            data["snapshot"] = snapshot_to_dict(snapshot)  # type: ignore[arg-type]
        self._to(plan, State.REJECTED, self.actors[Role.SYSTEM], code, data=data)

    def _to(
        self,
        plan: Plan,
        dst: State,
        actor: Actor,
        reason: str,
        data: dict[str, object] | None = None,
    ) -> None:
        assert_transition(plan.state, dst, actor.role)
        if actor.actor_id == plan.spotted_by and dst in APPROVING:
            raise SeparationOfDuties("spotter cannot approve")
        if actor.role == Role.SCOUT and dst in APPROVING:
            raise SeparationOfDuties("scout role cannot approve")
        payload = dict(data or {})
        if dst == State.SIZED:
            self._guard_size(plan, payload)
        if dst == State.AWAITING_SIGNATURE:
            self._guard_ticket(plan, payload)
        if dst == State.SUBMITTING:
            if plan.submit_count >= 1:
                raise AlreadySubmitted(plan.state.value)
            payload["signature"] = clean_signature(str(payload.get("signature", "")))
        if dst == State.CONFIRMED and (plan.submit_count != 1 or not plan.signature):
            raise NoTrade("confirm requires a single recorded signature")
        self._commit(
            {
                "type": "transition",
                "ts": self.clock.now().isoformat(),
                "plan_id": plan.id,
                "actor_role": actor.role.value,
                "actor_id": actor.actor_id,
                "from": plan.state.value,
                "to": dst.value,
                "reason": reason,
                "data": payload,
            }
        )

    def _guard_size(self, plan: Plan, data: dict[str, object]) -> None:
        if not plan.skeptic_passed or not plan.skeptic_actor_id:
            raise NoTrade("skeptic has not passed")
        if plan.skeptic_actor_id == plan.spotted_by:
            raise SeparationOfDuties("spotter cannot pass the challenge")
        size = D(data["size"], name="size")
        proposed = D(data["proposed"], name="proposed")
        stop = D(data["stop_loss"], name="stop_loss")
        if size <= 0 or size > proposed or size > self.settings.MAX_ORDER_DEBIT:
            raise NoTrade("risk raised size")
        if stop != size:
            raise NoTrade("stop must equal the debit at risk")
        if plan.thesis is None or not plan.thesis.invalidation or not plan.thesis.exit_plan:
            raise NoTrade("thesis is missing an invalidation or an exit plan")

    def _guard_ticket(self, plan: Plan, data: dict[str, object]) -> None:
        raw = data.get("ticket")
        if not isinstance(raw, dict):
            raise NoTrade("ticket missing")
        ticket = Ticket.from_dict(raw)
        if plan.size_sol is None or ticket.sol_amount != plan.size_sol:
            raise NoTrade("ticket size differs from the sized debit")
        if ticket.mint != plan.mint or ticket.side != "buy":
            raise NoTrade("ticket does not match the plan")
        if ticket.url != order_url(plan.mint) or "?" in ticket.url or "#" in ticket.url:
            raise NoTrade("ticket url is not the plain pump.fun coin page")
        if ticket.slippage_bps != self.settings.MAX_SLIPPAGE_BPS or ticket.slippage_bps > 500:
            raise NoTrade("slippage was changed")

    def _assert_crew(self, plan: Plan, crew: dict[Role, Actor]) -> None:
        ids: list[str] = []
        for role in (Role.ANALYST, Role.SKEPTIC, Role.RISK, Role.EXECUTOR):
            actor = crew[role]
            if actor.role != role:
                raise SeparationOfDuties(f"{role.value} actor has the wrong role")
            if actor.actor_id == plan.spotted_by:
                raise SeparationOfDuties("spotter cannot approve")
            ids.append(actor.actor_id)
        if len(set(ids)) != len(ids):
            raise SeparationOfDuties("approving roles must be different actors")

    def _crew(self, override: dict[Role, Actor] | None) -> dict[Role, Actor]:
        crew = dict(self.actors)
        if override:
            crew.update(override)
        return crew

    def _used(self, *, mint: str | None = None, exclude: str = "") -> Decimal:
        total = Decimal(0)
        for plan in self.plans.values():
            if plan.id == exclude or plan.state not in AT_RISK_STATES or plan.size_sol is None:
                continue
            if mint is not None and plan.mint != mint:
                continue
            total += plan.size_sol
        return total

    def _expire_all(self) -> None:
        for plan in list(self.plans.values()):
            self._expire_one(plan)

    def _expire_one(self, plan: Plan) -> Plan:
        if (
            plan.state == State.AWAITING_SIGNATURE
            and plan.expires_at is not None
            and self.clock.now() >= plan.expires_at
        ):
            self._to(
                plan,
                State.EXPIRED,
                self.actors[Role.SYSTEM],
                "expired",
                data={"reasons": ["expired"], "detail": "approval ttl elapsed"},
            )
        return plan

    def _assert_single_submit(self, plan: Plan) -> None:
        if plan.submit_count >= 1 or plan.signature:
            raise AlreadySubmitted(plan.state.value)

    def _require_plan(self, plan_id: str) -> Plan:
        try:
            return self.plans[plan_id]
        except KeyError as exc:
            raise NoTrade(f"unknown plan {plan_id}") from exc

    def _require_trading(self) -> None:
        self._require_not_halted()
        if self.paused:
            raise NoTrade("paused")

    def _require_not_halted(self) -> None:
        if self.halted or self.journal.corrupt:
            raise HardStop(self.halt_reason or self.journal.corrupt or "halted")

    def _control_event(self, kind: str) -> dict[str, object]:
        actor = self.actors[Role.SYSTEM]
        return {
            "type": kind,
            "ts": self.clock.now().isoformat(),
            "plan_id": "",
            "actor_role": actor.role.value,
            "actor_id": actor.actor_id,
            "reason": kind,
            "data": {},
        }

    def _commit(self, event: dict[str, object]) -> None:
        if self.halted:
            raise HardStop(self.halt_reason or "halted")
        try:
            stored = self.journal.append(event)
        except OSError as exc:
            self._mark_halt(f"journal write failure: {exc}")
            raise HardStop(self.halt_reason) from exc
        try:
            self._apply(stored)
        except Exception as exc:
            self._mark_halt(f"journal apply failure: {exc}")
            raise HardStop(self.halt_reason) from exc

    def _mark_halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason
        try:
            self.halt_path.write_text(reason + "\n", encoding="utf-8")
        except OSError:
            pass

    def _replay(self, events: list[dict[str, object]]) -> None:
        for event in events:
            self._apply(event)

    def _apply(self, event: dict[str, object]) -> None:
        kind = str(event.get("type"))
        if kind == "pause":
            self.paused = True
            return
        if kind == "resume":
            self.paused = False
            return
        if kind == "plan_created":
            data = event["data"]
            if not isinstance(data, dict):
                raise JournalCorrupt("plan_created missing data")
            snapshot = snapshot_from_dict(data["snapshot"])
            created = datetime.fromisoformat(str(data["created_at"]))
            plan = Plan(
                id=str(event["plan_id"]),
                state=State.OBSERVED,
                snapshot=snapshot,
                spotted_by=str(event["actor_id"]),
                created_at=created,
            )
            self.plans[plan.id] = plan
            return
        if kind == "challenge_pass":
            plan = self.plans[str(event["plan_id"])]
            if str(event["actor_id"]) == plan.spotted_by:
                raise JournalCorrupt("spotter recorded a challenge pass")
            plan.skeptic_passed = True
            plan.skeptic_actor_id = str(event["actor_id"])
            return
        if kind != "transition":
            raise JournalCorrupt(f"unknown event {kind}")
        plan = self.plans[str(event["plan_id"])]
        src = State(str(event["from"]))
        dst = State(str(event["to"]))
        if plan.state != src:
            raise JournalCorrupt("replay state does not match the journal")
        assert_transition(src, dst, Role(str(event["actor_role"])))
        if dst in APPROVING and str(event["actor_id"]) == plan.spotted_by:
            raise JournalCorrupt("spotter approved a plan in the journal")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        self._mutate(plan, dst, str(event["reason"]), data)
        plan.state = dst

    def _mutate(self, plan: Plan, dst: State, reason: str, data: dict[str, object]) -> None:
        if dst == State.REVIEWED:
            thesis_raw = data.get("thesis")
            snap_raw = data.get("snapshot")
            if not isinstance(thesis_raw, dict) or not isinstance(snap_raw, dict):
                raise JournalCorrupt("reviewed event is missing the thesis")
            plan.thesis = Thesis.from_dict(thesis_raw)
            plan.snapshot = snapshot_from_dict(snap_raw)
            plan.proposed_size_sol = plan.thesis.proposed_size_sol
            return
        if dst == State.SIZED:
            plan.proposed_size_sol = D(data["proposed"], name="proposed")
            plan.size_sol = D(data["size"], name="size")
            plan.stop_loss_sol = D(data["stop_loss"], name="stop_loss")
            plan.limiting_cap = str(data.get("limiting") or "")
            plan.size_reduced = bool(data.get("reduced"))
            if plan.size_sol > plan.proposed_size_sol or plan.stop_loss_sol != plan.size_sol:
                raise JournalCorrupt("journal records a size increase")
            return
        if dst == State.AWAITING_SIGNATURE:
            raw = data.get("ticket")
            if not isinstance(raw, dict):
                raise JournalCorrupt("ticket missing")
            plan.ticket = Ticket.from_dict(raw)
            plan.expires_at = plan.ticket.expires_at
            if plan.ticket.url != order_url(plan.mint) or plan.ticket.side != "buy":
                raise JournalCorrupt("ticket url is not the plain coin page")
            return
        if dst == State.SUBMITTING:
            plan.signature = str(data["signature"])
            plan.submit_count += 1
            if plan.submit_count != 1:
                raise JournalCorrupt("more than one submit")
            return
        if dst == State.CONFIRMED:
            slot = data.get("slot")
            plan.confirmed_slot = int(slot) if isinstance(slot, int) else None
            return
        if dst in {State.REJECTED, State.VETOED, State.EXPIRED, State.UNRESOLVED}:
            reasons = data.get("reasons")
            plan.reasons = [str(item) for item in reasons] if isinstance(reasons, list) else [reason]
            plan.reason_detail = str(data.get("detail") or "")
            snap_raw = data.get("snapshot")
            if isinstance(snap_raw, dict):
                plan.snapshot = snapshot_from_dict(snap_raw)


def clean_signature(value: str) -> str:
    if not isinstance(value, str):
        raise NoTrade("paste only the transaction signature")
    if any(char.isspace() for char in value) or value.startswith("[") or value.startswith("{"):
        raise NoTrade("refusing secret-like input; paste only the transaction signature")
    if not is_signature(value):
        raise NoTrade("not a Solana transaction signature")
    return value


def format_plan(plan: Plan) -> str:
    head = f"{plan.id} {plan.state.value} {plan.ticker} {plan.mint} pool {plan.snapshot.pool_address}"
    if plan.reasons:
        head = f"{head} {','.join(plan.reasons)}"
    lines = [head]
    if plan.reason_detail:
        lines.append(f"detail: {plan.reason_detail}")
    if plan.size_sol is not None:
        proposed = plan.proposed_size_sol if plan.proposed_size_sol is not None else plan.size_sol
        lines.append(
            f"size_sol: {dec_str(plan.size_sol)} proposed_sol: {dec_str(proposed)} "
            f"reduced: {'yes' if plan.size_reduced else 'no'} cap: {plan.limiting_cap} "
            f"stop_loss_sol: {dec_str(plan.stop_loss_sol or plan.size_sol)}"
        )
    if plan.thesis is not None:
        lines.append(f"invalidation: {plan.thesis.invalidation}")
        lines.append(f"exit: {plan.thesis.exit_plan}")
    if plan.ticket is not None:
        lines.append(format_ticket(plan))
    if plan.signature:
        lines.append(f"signature: {plan.signature}")
        lines.append(f"submit_count: {plan.submit_count}")
    return "\n".join(lines)


def format_ticket(plan: Plan) -> str:
    ticket = plan.ticket
    if ticket is None:
        return ""
    return "\n".join(
        [
            "ORDER TICKET",
            "The desk does not sign and does not send this order.",
            f"plan_id: {plan.id}",
            f"mint: {ticket.mint}",
            f"side: {ticket.side}",
            f"sol_amount: {dec_str(ticket.sol_amount)}",
            f"slippage_bps: {ticket.slippage_bps}",
            f"url: {ticket.url}",
            f"expires_at: {ticket.expires_at.isoformat()}",
            "Open that url in your own wallet, buy at most sol_amount, then:",
            f"python -m desk record {plan.id} <signature>",
        ]
    )
