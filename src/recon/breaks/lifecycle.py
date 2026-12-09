"""The break state machine: an explicit transition table, and nothing outside it (FR-26).

The legal moves are data, in ``TRANSITIONS``, not a chain of ``if`` statements
spread across the code. Any move not in the table raises, so a whole class of
bugs becomes one parametrised test that walks every illegal pair.

The ordinary path is OPEN, TRIAGED, PROPOSED, AWAITING_APPROVAL, APPROVED,
POSTED. A rejection is not terminal: it returns the break to the open queue.
ESCALATED is where a break goes when it has outlived its welcome, and from
there it is either picked up again or written off.

Three states are resolved: POSTED, AUTO_RESOLVED and WRITTEN_OFF. No transition
leaves a resolved state, and none ever will: a resolved break never reopens. If
its subject reappears, a new break is opened whose ``supersedes`` points at it,
because flipping a resolved break back to open would destroy the meaning of the
approval attached to it.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum


class BreakState(StrEnum):
    OPEN = "open"
    TRIAGED = "triaged"
    PROPOSED = "proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    POSTED = "posted"
    REJECTED = "rejected"
    AUTO_RESOLVED = "auto_resolved"
    ESCALATED = "escalated"
    WRITTEN_OFF = "written_off"


S = BreakState

# state -> the states it may move to. A state missing here is a bug the tests catch.
TRANSITIONS: Mapping[BreakState, frozenset[BreakState]] = {
    S.OPEN: frozenset({S.TRIAGED, S.AUTO_RESOLVED, S.ESCALATED}),
    S.TRIAGED: frozenset({S.PROPOSED, S.AUTO_RESOLVED, S.ESCALATED}),
    S.PROPOSED: frozenset({S.AWAITING_APPROVAL, S.TRIAGED, S.ESCALATED}),
    S.AWAITING_APPROVAL: frozenset({S.APPROVED, S.REJECTED, S.ESCALATED}),
    S.APPROVED: frozenset({S.POSTED}),
    S.REJECTED: frozenset({S.OPEN}),  # back to the queue, with the reason recorded elsewhere
    S.ESCALATED: frozenset({S.TRIAGED, S.WRITTEN_OFF}),
    S.POSTED: frozenset(),
    S.AUTO_RESOLVED: frozenset(),
    S.WRITTEN_OFF: frozenset(),
}

# Resolved is terminal: exactly the states with no way out.
RESOLVED: frozenset[BreakState] = frozenset(s for s, targets in TRANSITIONS.items() if not targets)


class IllegalTransitionError(ValueError):
    """A move the transition table does not contain."""


def is_resolved(state: BreakState) -> bool:
    return state in RESOLVED


def transition(current: BreakState, target: BreakState) -> BreakState:
    """``target``, if a break in ``current`` may move there; otherwise raise.

    Staying where you are is not a transition.
    """
    if target not in TRANSITIONS[current]:
        allowed = ", ".join(sorted(s.value for s in TRANSITIONS[current])) or "nowhere"
        raise IllegalTransitionError(
            f"a break cannot move from {current.value} to {target.value}: it may go to {allowed}"
        )
    return target
