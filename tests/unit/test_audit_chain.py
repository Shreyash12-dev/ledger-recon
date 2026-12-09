"""The hash chain, without a database: the serialiser, the hash formula, and the walk.

The canonical form is pinned by literal strings written out by hand, not by
calling the serialiser, so a change to the serialiser that would silently
invalidate every stored hash fails here first.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from enum import StrEnum

import pytest

from recon.audit.chain import (
    GENESIS_HASH,
    ChainedEvent,
    canonical_json,
    event_hash,
    format_timestamp,
    to_json_value,
    walk,
)

T0 = datetime(2026, 12, 10, 5, 6, 7, tzinfo=UTC)


# --- canonical JSON -----------------------------------------------------------------------


def test_keys_are_sorted_and_there_is_no_whitespace() -> None:
    value = {"b": 1, "a": [True, None, "x"], "c": {"z": False, "y": -3}}
    assert canonical_json(value) == '{"a":[true,null,"x"],"b":1,"c":{"y":-3,"z":false}}'


def test_key_order_of_the_input_does_not_matter() -> None:
    assert canonical_json({"a": 1, "b": 2}) == canonical_json({"b": 2, "a": 1})


def test_booleans_are_not_integers() -> None:
    assert canonical_json([True, 1, False, 0]) == "[true,1,false,0]"


def test_integers_of_any_size_are_written_exactly() -> None:
    assert canonical_json([-(2**70), 0, 2**70]) == (
        "[-1180591620717411303424,0,1180591620717411303424]"
    )


@pytest.mark.parametrize("bad", [1.0, 0.5, float("nan"), float("inf"), {"a": [2.5]}])
def test_floats_are_refused_anywhere(bad: object) -> None:
    with pytest.raises(TypeError, match="float"):
        canonical_json(bad)  # type: ignore[arg-type]


def test_keys_must_be_strings() -> None:
    with pytest.raises(TypeError, match="key"):
        canonical_json({1: "a"})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('say "hi"', r'"say \"hi\""'),
        ("back\\slash", r'"back\\slash"'),
        ("a/b", '"a/b"'),  # solidus is not escaped
        ("\x7f", '"' + chr(92) + 'u007f"'),  # DEL is ASCII but not printable
        ("line\nnext\ttab\rcr\bbs\fff", r'"line\nnext\ttab\rcr\bbs\fff"'),
        ("\x01\x1f", r'"\u0001\u001f"'),
        ("caf\u00e9", r'"caf\u00e9"'),
        ("\u20b9 100", r'"\u20b9 100"'),  # the rupee sign
        ("\U0001f600", r'"\ud83d\ude00"'),  # outside the BMP: a surrogate pair
    ],
)
def test_strings_are_escaped_to_plain_ascii(text: str, expected: str) -> None:
    out = canonical_json(text)
    assert out == expected
    assert out.isascii()


# --- normalising a payload before it is stored and hashed ---------------------------------


class Colour(StrEnum):
    RED = "red"


def test_to_json_value_converts_what_has_one_obvious_form() -> None:
    value = {
        "when": T0,
        "day": date(2026, 12, 1),
        "pair": (1, "a"),
        "colour": Colour.RED,
        "nested": {"keys": ["x"]},
    }
    converted = to_json_value(value)
    assert converted == {
        "when": "2026-12-10T05:06:07.000000Z",
        "day": "2026-12-01",
        "pair": [1, "a"],
        "colour": "red",
        "nested": {"keys": ["x"]},
    }
    assert type(converted["colour"]) is str  # type: ignore[index]


@pytest.mark.parametrize("bad", [1.5, {1, 2}, b"bytes", object(), {"a": {2: "b"}}])
def test_to_json_value_refuses_what_has_no_canonical_form(bad: object) -> None:
    with pytest.raises(TypeError):
        to_json_value(bad)


def test_to_json_value_refuses_a_nul_character() -> None:
    # Postgres jsonb cannot store U+0000, so refuse it before the database does.
    with pytest.raises(ValueError, match="U\\+0000"):
        to_json_value({"note": "a\x00b"})


# --- timestamps ---------------------------------------------------------------------------


def test_timestamps_have_one_fixed_width_utc_format() -> None:
    assert format_timestamp(T0) == "2026-12-10T05:06:07.000000Z"
    assert format_timestamp(T0.replace(microsecond=42)) == "2026-12-10T05:06:07.000042Z"


def test_timestamps_in_another_zone_are_rendered_in_utc() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    assert format_timestamp(datetime(2026, 12, 10, 10, 36, 7, tzinfo=ist)) == (
        "2026-12-10T05:06:07.000000Z"
    )


def test_a_naive_timestamp_is_refused() -> None:
    with pytest.raises(ValueError, match="naive"):
        format_timestamp(datetime(2026, 12, 10, 5, 6, 7))  # naive on purpose


# --- the hash -----------------------------------------------------------------------------


def event(seq: int, prev_hash: str, **changes: object) -> ChainedEvent:
    base = ChainedEvent(
        seq=seq,
        occurred_at=T0 + timedelta(seconds=seq),
        actor="recon-engine",
        actor_kind="engine",
        action="break_opened",
        subject=f"break:{seq:064x}",
        run_id=7,
        payload={"amount_minor": 1000 + seq, "currency": "INR"},
        prev_hash=prev_hash,
        hash="",
    )
    base = replace(base, **changes)  # type: ignore[arg-type]
    return replace(base, hash=event_hash(base))


def test_genesis_is_sixty_four_zeros() -> None:
    assert GENESIS_HASH == "0" * 64


def test_hash_is_sha256_of_prev_hash_then_canonical_event_without_hash() -> None:
    first = event(1, GENESIS_HASH)
    # Written out by hand: every field but ``hash``, keys sorted, no whitespace.
    body = (
        '{"action":"break_opened","actor":"recon-engine","actor_kind":"engine",'
        '"occurred_at":"2026-12-10T05:06:08.000000Z",'
        '"payload":{"amount_minor":1001,"currency":"INR"},'
        f'"prev_hash":"{GENESIS_HASH}","run_id":7,'
        f'"seq":1,"subject":"break:{1:064x}"}}'
    )
    expected = hashlib.sha256((GENESIS_HASH + body).encode("ascii")).hexdigest()
    assert first.hash == expected


def test_a_null_run_id_is_hashed_as_null() -> None:
    assert '"run_id":null' in canonical_json(event(1, GENESIS_HASH, run_id=None).body())


@pytest.mark.parametrize(
    "change",
    [
        {"seq": 2},
        {"occurred_at": T0},
        {"actor": "someone"},
        {"actor_kind": "human"},
        {"action": "break_resolved"},
        {"subject": "break:other"},
        {"run_id": 8},
        {"payload": {"amount_minor": 1002, "currency": "INR"}},
        {"prev_hash": "f" * 64},
    ],
)
def test_every_field_is_covered_by_the_hash(change: dict[str, object]) -> None:
    original = event(1, GENESIS_HASH)
    assert event_hash(replace(original, **change)) != original.hash  # type: ignore[arg-type]


# --- walking a chain ----------------------------------------------------------------------


def chain(n: int) -> list[ChainedEvent]:
    events: list[ChainedEvent] = []
    prev = GENESIS_HASH
    for seq in range(1, n + 1):
        events.append(event(seq, prev))
        prev = events[-1].hash
    return events


def test_an_intact_chain_verifies() -> None:
    events = chain(5)
    report = walk(events)
    assert report.ok
    assert report.checked == 5
    assert report.broken_at is None
    assert (report.head_seq, report.head_hash) == (5, events[-1].hash)


def test_an_empty_chain_verifies() -> None:
    report = walk([])
    assert report.ok
    assert report.checked == 0
    assert report.head_seq is None


def test_gaps_in_seq_are_not_breaks() -> None:
    # A rolled-back transaction consumes sequence values, so seq may skip.
    events: list[ChainedEvent] = []
    prev = GENESIS_HASH
    for seq in (1, 2, 5, 9):
        events.append(event(seq, prev))
        prev = events[-1].hash
    assert walk(events).ok


def test_an_altered_event_is_named() -> None:
    events = chain(5)
    events[2] = replace(events[2], payload={"amount_minor": 9999, "currency": "INR"})
    report = walk(events)
    assert not report.ok
    assert report.broken_at == 3
    assert report.checked == 3
    assert "altered" in (report.reason or "")


def test_an_altered_and_rehashed_event_breaks_the_link_after_it() -> None:
    events = chain(5)
    forged = replace(events[2], payload={"amount_minor": 9999, "currency": "INR"})
    events[2] = replace(forged, hash=event_hash(forged))
    report = walk(events)
    assert report.broken_at == 4
    assert "seq 3" in (report.reason or "")


def test_a_deleted_middle_event_is_detected_at_the_next_one() -> None:
    events = chain(5)
    del events[2]
    report = walk(events)
    assert report.broken_at == 4
    assert "seq 2" in (report.reason or "")


def test_a_deleted_first_event_is_detected() -> None:
    report = walk(chain(5)[1:])
    assert report.broken_at == 2
    assert "genesis" in (report.reason or "")


def test_swapped_events_are_detected() -> None:
    events = chain(5)
    events[1], events[2] = events[2], events[1]
    assert walk(events).broken_at == 3


def test_a_payload_that_is_no_longer_canonical_is_a_break_not_a_crash() -> None:
    events = chain(3)
    # Someone with database access wrote 1.5 into a payload.
    events[1] = replace(events[1], payload={"amount_minor": 1.5})
    report = walk(events)
    assert report.broken_at == 2
    assert "float" in (report.reason or "")


# --- what a break reports: expected versus found, and how many verified -------------------


def test_an_intact_chain_reports_every_event_verified() -> None:
    report = walk(chain(5))
    assert report.verified == 5
    assert (report.expected, report.found) == (None, None)


def test_an_altered_event_reports_the_recomputed_hash_against_the_stored_one() -> None:
    events = chain(5)
    stored = events[2].hash
    events[2] = replace(events[2], payload={"amount_minor": 9999, "currency": "INR"})
    report = walk(events)
    assert report.verified == 2
    assert report.field == "hash"
    assert report.expected == event_hash(events[2])
    assert report.found == stored
    assert report.expected != report.found


def test_a_broken_link_reports_the_predecessor_hash_against_the_stored_prev_hash() -> None:
    events = chain(5)
    del events[2]  # seq 3
    report = walk(events)
    assert report.verified == 2
    assert report.field == "prev_hash"
    assert report.expected == events[1].hash  # seq 2, the last that verified
    assert report.found == events[2].prev_hash  # seq 4 still names seq 3


def test_a_missing_genesis_reports_the_genesis_hash_as_expected() -> None:
    events = chain(3)[1:]
    report = walk(events)
    assert report.verified == 0
    assert report.field == "prev_hash"
    assert report.expected == GENESIS_HASH
    assert report.found == events[0].prev_hash


def test_a_payload_with_no_canonical_form_says_what_it_found() -> None:
    events = chain(3)
    events[1] = replace(events[1], payload={"amount_minor": 1.5})
    report = walk(events)
    assert report.field == "payload"
    assert "1.5" in (report.found or "")
