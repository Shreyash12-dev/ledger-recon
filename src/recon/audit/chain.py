"""The hash chain: canonical serialisation, the hash formula, and walking a chain.

    hash(n) = sha256( hash(n-1) || canonical_json(event_n without hash) )

The serialiser is written out here rather than delegated to ``json.dumps``,
because every stored hash depends on its exact output. A library that changed
its defaults in a minor version would silently invalidate the whole log. The
canonical form is:

* object keys sorted by code point, no insignificant whitespace;
* ``null``, ``true``, ``false``, and integers in plain decimal, of any size;
* no floats at all: an amount is an integer in minor units, so a float in an
  event is a bug, and is refused;
* strings in plain ASCII: ``\\"``, ``\\\\``, ``\\b``, ``\\f``, ``\\n``, ``\\r``
  and ``\\t`` escaped by name, every other character outside printable ASCII
  as a lowercase four-digit unicode escape (DEL, 0x7f, included), with
  characters beyond the Basic Multilingual Plane written as a surrogate pair;
* timestamps in UTC as ``YYYY-MM-DDTHH:MM:SS.ffffffZ``, always six fractional
  digits, so one instant has exactly one spelling.

That is byte-for-byte what ``json.dumps(value, sort_keys=True,
separators=(",", ":"), ensure_ascii=True)`` writes today, and a property test
holds the two together. If they ever diverge, this module is the one that is
right, because it is the one the stored hashes were made with.

Nothing here touches a database, so the chain can be checked from any source of
events.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from recon.clock import format_date

type JsonValue = bool | int | str | list[JsonValue] | dict[str, JsonValue] | None

GENESIS_HASH = "0" * (2 * hashlib.sha256().digest_size)  # the predecessor of the first event

BACKSLASH = "\\"
_NAMED_ESCAPES = {
    '"': BACKSLASH + '"',
    BACKSLASH: BACKSLASH + BACKSLASH,
    "\b": BACKSLASH + "b",
    "\f": BACKSLASH + "f",
    "\n": BACKSLASH + "n",
    "\r": BACKSLASH + "r",
    "\t": BACKSLASH + "t",
}
# Printable ASCII, space to tilde, less the quote and the backslash: written as they are.
_VERBATIM = re.compile(r"[ !#-\[\]-~]*")
_FIRST_PRINTABLE, _LAST_PRINTABLE = ord(" "), ord("~")
_BMP_END = 0x10000
_HIGH_SURROGATE, _LOW_SURROGATE, _TEN_BITS = 0xD800, 0xDC00, 0x3FF


def _unicode_escape(code: int) -> str:
    return BACKSLASH + "u" + format(code, "04x")


def _write_string(text: str, out: list[str]) -> None:
    out.append('"')
    if _VERBATIM.fullmatch(text):
        out.append(text)
    else:
        for char in text:
            code = ord(char)
            if char in _NAMED_ESCAPES:
                out.append(_NAMED_ESCAPES[char])
            elif _FIRST_PRINTABLE <= code <= _LAST_PRINTABLE:
                out.append(char)
            elif code < _BMP_END:
                out.append(_unicode_escape(code))
            else:
                offset = code - _BMP_END
                out.append(_unicode_escape(_HIGH_SURROGATE | (offset >> 10)))
                out.append(_unicode_escape(_LOW_SURROGATE | (offset & _TEN_BITS)))
    out.append('"')


def _no_canonical_form(value: object) -> TypeError:
    # Floats land here too: an amount is an integer, so a float in an event is a bug.
    return TypeError(f"{type(value).__name__} {value!r} has no canonical JSON form")


def _scalar(value: object) -> str:
    # bool before int: True is an int in Python, and must not be written as 1.
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return format(int(value), "d")
    raise _no_canonical_form(value)


def _write(value: object, out: list[str]) -> None:
    if isinstance(value, str):
        _write_string(value, out)
    elif isinstance(value, list):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out)
        out.append("]")
    elif isinstance(value, dict):
        bad = [key for key in value if not isinstance(key, str)]
        if bad:
            raise TypeError(f"object key {bad[0]!r} is not a string")
        out.append("{")
        for index, key in enumerate(sorted(value)):
            if index:
                out.append(",")
            _write_string(key, out)
            out.append(":")
            _write(value[key], out)
        out.append("}")
    else:
        out.append(_scalar(value))


def canonical_json(value: JsonValue) -> str:
    """``value`` in the one canonical spelling described in the module docstring."""
    out: list[str] = []
    _write(value, out)
    return "".join(out)


def format_timestamp(instant: datetime) -> str:
    """An aware instant as ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` in UTC: one width, always."""
    if instant.utcoffset() is None:
        raise ValueError(f"an audit timestamp must be aware, got naive {instant!r}")
    u = instant.astimezone(UTC)
    return (
        f"{u.year:04d}-{u.month:02d}-{u.day:02d}T"
        f"{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{u.microsecond:06d}Z"
    )


def to_json_value(value: object) -> JsonValue:  # noqa: PLR0911 -- one return per JSON type
    """``value`` as plain JSON types, the form an event payload is stored and hashed in.

    Tuples become lists, dates and instants become their fixed text forms, and
    string or integer subclasses (enums) become plain ``str`` and ``int``, so
    that what is hashed is exactly what jsonb gives back. Anything else,
    floats included, raises ``TypeError``.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("a string in an audit payload cannot hold U+0000: jsonb refuses it")
        return str.__str__(value)
    if isinstance(value, datetime):  # before date: a datetime is a date
        return format_timestamp(value)
    if isinstance(value, date):
        return format_date(value)
    if isinstance(value, Mapping):
        out: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"object key {key!r} is not a string")
            out[str.__str__(key)] = to_json_value(item)
        return out
    if isinstance(value, list | tuple):
        return [to_json_value(item) for item in value]
    raise _no_canonical_form(value)


def digest(value: object) -> str:
    """sha256 of ``value``'s canonical form: how an event pins a document stored elsewhere."""
    return hashlib.sha256(canonical_json(to_json_value(value)).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ChainedEvent:
    """One event as stored: every column of ``audit_event``."""

    seq: int
    occurred_at: datetime
    actor: str
    actor_kind: str
    action: str
    subject: str
    run_id: int | None
    payload: JsonValue
    prev_hash: str
    hash: str

    def body(self) -> dict[str, JsonValue]:
        """The event without its own hash: what the hash is taken over."""
        return {
            "seq": self.seq,
            "occurred_at": format_timestamp(self.occurred_at),
            "actor": self.actor,
            "actor_kind": self.actor_kind,
            "action": self.action,
            "subject": self.subject,
            "run_id": self.run_id,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
        }


def event_hash(event: ChainedEvent) -> str:
    """sha256 over the predecessor's hash, then the canonical event without its hash."""
    material = event.prev_hash + canonical_json(event.body())
    return hashlib.sha256(material.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Fault:
    """Why one event does not verify: which field, what it should be, and what it is."""

    reason: str
    field: str  # prev_hash, hash, or payload
    expected: str
    found: str


@dataclass(frozen=True)
class ChainReport:
    """What walking a chain found. ``broken_at`` is the first seq that fails, if any.

    For a break, ``field``, ``expected`` and ``found`` say what was compared: the
    predecessor's hash against the stored ``prev_hash``, or the recomputed hash
    against the stored ``hash``.
    """

    checked: int  # events examined, the broken one included
    head_seq: int | None  # the last event that verified
    head_hash: str  # its hash, or the genesis hash for an empty chain
    broken_at: int | None = None
    reason: str | None = None
    field: str | None = None
    expected: str | None = None
    found: str | None = None

    @property
    def ok(self) -> bool:
        return self.broken_at is None

    @property
    def verified(self) -> int:
        """Events that verified: all of them, or every one before the break."""
        return self.checked if self.ok else self.checked - 1


def walk(events: Iterable[ChainedEvent]) -> ChainReport:
    """Check ``events``, in seq order, from the genesis event; stop at the first break.

    Gaps in seq are allowed: a rolled-back transaction uses up sequence values.
    What is checked is that each event names its predecessor's hash, and that
    its own stored hash is the hash of its contents.

    An event removed from the end of the chain leaves no trace in what remains;
    that is the limit of any hash chain. Record ``head_seq`` and ``head_hash``
    somewhere else to detect it.
    """
    checked = 0
    head_seq: int | None = None
    head_hash = GENESIS_HASH
    for event in events:
        checked += 1
        fault = _fault(event, head_seq, head_hash)
        if fault is not None:
            return ChainReport(
                checked,
                head_seq,
                head_hash,
                broken_at=event.seq,
                reason=fault.reason,
                field=fault.field,
                expected=fault.expected,
                found=fault.found,
            )
        head_seq, head_hash = event.seq, event.hash
    return ChainReport(checked, head_seq, head_hash)


def _fault(event: ChainedEvent, head_seq: int | None, head_hash: str) -> Fault | None:
    """Why ``event`` cannot follow the verified head, or None if it can."""
    if event.prev_hash != head_hash:
        if head_seq is None:
            reason = (
                f"seq {event.seq} does not start from the genesis hash: "
                "an event before it was removed, or it was altered"
            )
        else:
            reason = (
                f"seq {event.seq} does not follow seq {head_seq}: its prev_hash is not the "
                f"hash of seq {head_seq}, so an event between them was removed, or seq "
                f"{head_seq} was altered and rehashed"
            )
        return Fault(reason, "prev_hash", expected=head_hash, found=event.prev_hash)
    try:
        recomputed = event_hash(event)
    except (TypeError, ValueError) as exc:
        return Fault(
            f"seq {event.seq} was altered: its contents have no canonical form ({exc})",
            "payload",
            expected="contents with a canonical JSON form",
            found=str(exc),
        )
    if recomputed != event.hash:
        return Fault(
            f"seq {event.seq} was altered: its stored hash does not match its contents",
            "hash",
            expected=recomputed,
            found=event.hash,
        )
    return None
