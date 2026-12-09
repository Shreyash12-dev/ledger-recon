"""The break state machine: an explicit transition table, and nothing outside it.

Every illegal pair is enumerated below as its own parametrised case, so a new
state or a loosened table changes this file's cases rather than slipping by.
"""

import itertools

import pytest

from recon.breaks.lifecycle import (
    RESOLVED,
    TRANSITIONS,
    BreakState,
    IllegalTransitionError,
    is_resolved,
    transition,
)

S = BreakState
ALL_PAIRS = list(itertools.product(BreakState, repeat=2))
LEGAL = [(a, b) for a, b in ALL_PAIRS if b in TRANSITIONS[a]]
ILLEGAL = [(a, b) for a, b in ALL_PAIRS if b not in TRANSITIONS[a]]


def test_the_machine_has_the_ten_states_the_design_names() -> None:
    assert {s.name for s in BreakState} == {
        "OPEN", "TRIAGED", "PROPOSED", "AWAITING_APPROVAL", "APPROVED",
        "POSTED", "REJECTED", "AUTO_RESOLVED", "ESCALATED", "WRITTEN_OFF",
    }  # fmt: skip


def test_the_table_has_a_row_for_every_state() -> None:
    assert set(TRANSITIONS) == set(BreakState)


def test_the_pairs_split_cleanly_into_legal_and_illegal() -> None:
    assert len(LEGAL) + len(ILLEGAL) == len(BreakState) ** 2
    assert LEGAL  # a table that allows nothing is not a machine
    assert len(ILLEGAL) > len(LEGAL)


@pytest.mark.parametrize(("current", "target"), LEGAL, ids=lambda s: s.name)
def test_every_legal_transition_is_accepted(current: BreakState, target: BreakState) -> None:
    assert transition(current, target) is target


@pytest.mark.parametrize(("current", "target"), ILLEGAL, ids=lambda s: s.name)
def test_every_illegal_transition_raises(current: BreakState, target: BreakState) -> None:
    with pytest.raises(IllegalTransitionError, match=f"{current.value}.*{target.value}"):
        transition(current, target)


def test_staying_where_you_are_is_not_a_transition() -> None:
    for state in BreakState:
        with pytest.raises(IllegalTransitionError):
            transition(state, state)


# --- the shape the design asks for ----------------------------------------------------------


def test_the_resolved_states_are_posted_auto_resolved_and_written_off() -> None:
    assert {S.POSTED, S.AUTO_RESOLVED, S.WRITTEN_OFF} == RESOLVED
    assert {s for s in BreakState if is_resolved(s)} == RESOLVED


@pytest.mark.parametrize("state", sorted(RESOLVED), ids=lambda s: s.name)
def test_nothing_leaves_a_resolved_state(state: BreakState) -> None:
    assert TRANSITIONS[state] == frozenset()
    for target in BreakState:
        with pytest.raises(IllegalTransitionError):
            transition(state, target)


def test_a_resolved_state_is_exactly_one_with_no_way_out() -> None:
    assert {s for s, targets in TRANSITIONS.items() if not targets} == RESOLVED


def test_a_rejection_returns_the_break_to_the_open_queue() -> None:
    assert TRANSITIONS[S.REJECTED] == {S.OPEN}


def test_the_ordinary_path_runs_from_open_to_posted() -> None:
    path = [S.OPEN, S.TRIAGED, S.PROPOSED, S.AWAITING_APPROVAL, S.APPROVED, S.POSTED]
    for current, target in itertools.pairwise(path):
        assert transition(current, target) is target


def test_every_state_can_be_reached_from_open() -> None:
    reached, frontier = {S.OPEN}, [S.OPEN]
    while frontier:
        for target in TRANSITIONS[frontier.pop()]:
            if target not in reached:
                reached.add(target)
                frontier.append(target)
    assert reached == set(BreakState)


def test_an_unknown_state_name_is_not_a_state() -> None:
    with pytest.raises(ValueError, match="reopened"):
        BreakState("reopened")
