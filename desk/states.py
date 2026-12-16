"""Explicit plan states and the only transitions the desk will apply."""

from enum import Enum

from desk.errors import InvalidTransition


class State(str, Enum):
    OBSERVED = "OBSERVED"
    REVIEWED = "REVIEWED"
    VETOED = "VETOED"
    SIZED = "SIZED"
    AWAITING_SIGNATURE = "AWAITING_SIGNATURE"
    SUBMITTING = "SUBMITTING"
    UNRESOLVED = "UNRESOLVED"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class Role(str, Enum):
    SCOUT = "scout"
    ANALYST = "analyst"
    SKEPTIC = "skeptic"
    RISK = "risk"
    EXECUTOR = "executor"
    LOGGER = "logger"
    SYSTEM = "system"


# Terminal for the state machine. CONFIRMED still counts as an open position
# for exposure, but it has no outgoing edge.
ALLOWED: dict[State, frozenset[State]] = {
    State.OBSERVED: frozenset({State.REVIEWED, State.VETOED, State.REJECTED}),
    State.REVIEWED: frozenset({State.VETOED, State.SIZED, State.REJECTED}),
    State.VETOED: frozenset(),
    State.SIZED: frozenset(
        {State.AWAITING_SIGNATURE, State.VETOED, State.EXPIRED, State.REJECTED}
    ),
    State.AWAITING_SIGNATURE: frozenset(
        {State.SUBMITTING, State.EXPIRED, State.VETOED, State.REJECTED}
    ),
    State.SUBMITTING: frozenset({State.CONFIRMED, State.REJECTED, State.UNRESOLVED}),
    # Lost response stays here until a later read. Never back to SUBMITTING.
    State.UNRESOLVED: frozenset({State.CONFIRMED, State.REJECTED}),
    State.CONFIRMED: frozenset(),
    State.REJECTED: frozenset(),
    State.EXPIRED: frozenset(),
}

ROLES: dict[tuple[State, State], frozenset[Role]] = {
    (State.OBSERVED, State.REVIEWED): frozenset({Role.ANALYST}),
    (State.OBSERVED, State.VETOED): frozenset({Role.SKEPTIC}),
    (State.OBSERVED, State.REJECTED): frozenset({Role.SCOUT, Role.SKEPTIC, Role.SYSTEM}),
    (State.REVIEWED, State.VETOED): frozenset({Role.SKEPTIC}),
    (State.REVIEWED, State.SIZED): frozenset({Role.RISK}),
    (State.REVIEWED, State.REJECTED): frozenset({Role.RISK, Role.SKEPTIC, Role.SYSTEM}),
    (State.SIZED, State.AWAITING_SIGNATURE): frozenset({Role.EXECUTOR}),
    (State.SIZED, State.VETOED): frozenset({Role.SKEPTIC}),
    (State.SIZED, State.EXPIRED): frozenset({Role.SYSTEM, Role.EXECUTOR}),
    (State.SIZED, State.REJECTED): frozenset({Role.EXECUTOR, Role.SYSTEM, Role.RISK}),
    (State.AWAITING_SIGNATURE, State.SUBMITTING): frozenset({Role.EXECUTOR}),
    (State.AWAITING_SIGNATURE, State.EXPIRED): frozenset({Role.SYSTEM, Role.EXECUTOR}),
    (State.AWAITING_SIGNATURE, State.VETOED): frozenset({Role.SKEPTIC}),
    (State.AWAITING_SIGNATURE, State.REJECTED): frozenset({Role.EXECUTOR, Role.SYSTEM}),
    (State.SUBMITTING, State.CONFIRMED): frozenset({Role.EXECUTOR}),
    (State.SUBMITTING, State.REJECTED): frozenset({Role.EXECUTOR, Role.SYSTEM}),
    (State.SUBMITTING, State.UNRESOLVED): frozenset({Role.EXECUTOR, Role.SYSTEM}),
    (State.UNRESOLVED, State.CONFIRMED): frozenset({Role.EXECUTOR}),
    (State.UNRESOLVED, State.REJECTED): frozenset({Role.EXECUTOR, Role.SYSTEM}),
}

# Moves that green-light a human buy. The spotter cannot make them.
APPROVING = frozenset(
    {
        State.REVIEWED,
        State.SIZED,
        State.AWAITING_SIGNATURE,
        State.SUBMITTING,
        State.CONFIRMED,
    }
)

OPEN_STATES = frozenset(
    {
        State.OBSERVED,
        State.REVIEWED,
        State.SIZED,
        State.AWAITING_SIGNATURE,
        State.SUBMITTING,
        State.UNRESOLVED,
        State.CONFIRMED,
    }
)

AT_RISK_STATES = frozenset(
    {
        State.SIZED,
        State.AWAITING_SIGNATURE,
        State.SUBMITTING,
        State.UNRESOLVED,
        State.CONFIRMED,
    }
)

TERMINAL = frozenset({State.VETOED, State.CONFIRMED, State.REJECTED, State.EXPIRED})


def assert_transition(src: State, dst: State, role: Role) -> None:
    allowed = ALLOWED[src]
    if dst not in allowed:
        raise InvalidTransition(f"{src.value} -> {dst.value} is not allowed")
    roles = ROLES.get((src, dst), frozenset())
    if role not in roles:
        raise InvalidTransition(
            f"{role.value} cannot move {src.value} -> {dst.value}"
        )
