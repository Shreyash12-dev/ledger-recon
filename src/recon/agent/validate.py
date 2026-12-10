"""Four checks on a model response, in this order, stopping at the first that fails.

1. **Schema.** The text parses as the contract (``recon.agent.contract``),
   which includes that the words name no cause code but ``cause``.
2. **Numbers.** Every numeric literal in the words (``explanation`` and
   ``uncertain_about``, the two fields a person reads) occurs in the input.
3. **References.** Every ``evidence_refs`` entry, and every reference in
   ``action_params``, is an id the input contained.
4. **Policy.** ``proposed_action`` is permitted for ``cause`` by policy.yaml.

The number check compares text with text, never value with value: a literal
is grounded when the same digits occur somewhere in the input. That makes it
blind to arithmetic on purpose. A sum the model worked out, however correct,
is a number the engine never produced, and it is rejected.

Literals are read whole: ``1,13,437`` is one number, not three, and commas and
trailing fractional zeros are presentation, so ``1,134.30`` and ``1134.3`` are
the same literal. Signs are not compared, because "a debit of 1,134.37" and
``-113437`` describe one amount. An amount the input holds in minor units may
also be written in major units, at the break currency's scale.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from pydantic import ValidationError

from recon.agent.config import Policy
from recon.agent.contract import ModelResponse
from recon.agent.payload import ModelInput
from recon.money import format_amount

# A run of digits with optional comma grouping and an optional fraction. No sign.
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_HASH = re.compile(r"[0-9a-f]{64}")
_LETTER = re.compile(r"[^\W\d_]")
_IDENTIFIER = re.compile(r"(?=.*[^\W\d_])(?=.*\d).*", re.DOTALL)  # a letter and a digit
_DATE_OR_TIME = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}(?::\d{2})?")
_ERRORS_SHOWN = 3


class Check(StrEnum):
    SCHEMA = "schema"
    NUMBERS = "numbers"
    REFS = "refs"
    POLICY = "policy"


ORDER = (Check.SCHEMA, Check.NUMBERS, Check.REFS, Check.POLICY)


@dataclass(frozen=True)
class Failure:
    check: Check
    reason: str


@dataclass(frozen=True)
class Verdict:
    response: ModelResponse | None  # set only when every check passed
    failure: Failure | None
    passed: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return self.failure is None


class _RejectedError(Exception):
    def __init__(self, check: Check, reason: str) -> None:
        super().__init__(reason)
        self.failure = Failure(check, reason)


# --- numbers ---------------------------------------------------------------------------------


def _normal(literal: str) -> str:
    """A literal without grouping, leading zeros or trailing fractional zeros."""
    whole, _, fraction = literal.replace(",", "").partition(".")
    whole = whole.lstrip("0") or "0"
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def numbers_in(text: str) -> list[str]:
    """Every numeric literal in ``text``, normalised, in the order they appear."""
    return [_normal(m.group().rstrip(",")) for m in _NUMBER.finditer(text)]


def identifiers(model_input: ModelInput) -> tuple[str, ...]:
    """Strings in the input that mix letters and digits (ids, keys), longest first."""
    found = {
        value
        for _, value in _leaves(model_input.payload())
        if isinstance(value, str) and _IDENTIFIER.fullmatch(value)
    }
    return tuple(sorted(found, key=lambda v: (-len(v), v)))


def words_numbers(text: str, model_input: ModelInput) -> list[str]:
    """The numbers in ``text`` once every identifier from the input is taken out of it.

    A reference such as ``pay_4786zf1r42nvm3`` is cited, not counted: its digits
    are not numbers the model wrote.
    """
    for identifier in identifiers(model_input):
        text = text.replace(identifier, " ")
    return numbers_in(text)


def _leaves(node: object, key: str = "") -> Iterator[tuple[str, object]]:
    if isinstance(node, dict):
        for name, value in node.items():
            yield from _leaves(value, str(name))
    elif isinstance(node, list):
        for item in node:
            yield from _leaves(item, key)
    else:
        yield key, node


def grounded_numbers(model_input: ModelInput) -> frozenset[str]:
    """Every literal the input lets the model write.

    Integers as they are, and, under a ``*_minor`` key, also in major units.
    Numbers inside strings with no letters in them (an amount as the source
    wrote it, a date), as they appear. From a string with letters, only the
    dates and times in it: the digits of an id, a hash or a narration are not
    numbers anybody stated.
    """
    scale = model_input.minor_unit_scale
    found: set[str] = set()
    for key, value in _leaves(model_input.payload()):
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int):
            found.add(_normal(str(abs(value))))
            if key.endswith("_minor"):
                found.add(_normal(format_amount(abs(value), scale)))
        elif isinstance(value, str) and not _HASH.fullmatch(value):
            if _LETTER.search(value):
                for match in _DATE_OR_TIME.finditer(value):
                    found.update(numbers_in(match.group()))
            else:
                found.update(numbers_in(value))
    return frozenset(found)


# --- the checks ------------------------------------------------------------------------------


def _schema(text: str) -> ModelResponse:
    try:
        return ModelResponse.model_validate_json(text)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        shown = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'response'}: {e['msg']}"
            for e in errors[:_ERRORS_SHOWN]
        )
        reason = f"the response does not fit the contract: {shown}"
        raise _RejectedError(Check.SCHEMA, reason) from exc


def _numbers(response: ModelResponse, model_input: ModelInput) -> None:
    allowed = grounded_numbers(model_input)
    words = " ".join(filter(None, (response.explanation, response.uncertain_about)))
    ungrounded = sorted({n for n in words_numbers(words, model_input) if n not in allowed})
    if ungrounded:
        raise _RejectedError(
            Check.NUMBERS,
            f"these numbers are not in the evidence: {', '.join(ungrounded)}. "
            "Write only numbers that appear in the data; do not compute any.",
        )


def _refs(response: ModelResponse, model_input: ModelInput) -> None:
    known = model_input.refs
    cited = [*response.evidence_refs, *response.params().refs()]
    invented = sorted({ref for ref in cited if ref not in known})
    if invented:
        raise _RejectedError(
            Check.REFS,
            f"these references are not in the input: {json.dumps(invented)}. "
            "Cite only refs that appear in the data.",
        )


def _policy(response: ModelResponse, policy: Policy) -> None:
    if not policy.permits(response.cause, response.proposed_action):
        allowed = sorted(a.value for a in policy.allowed_actions[response.cause])
        raise _RejectedError(
            Check.POLICY,
            f"{response.proposed_action.value} is not permitted for {response.cause.value}; "
            f"policy permits {', '.join(allowed)}",
        )


def validate(text: str, model_input: ModelInput, policy: Policy) -> Verdict:
    """Run the four checks on raw response ``text``, in order, stopping at the first failure."""
    passed: list[Check] = []
    try:
        response = _schema(text)
        passed.append(Check.SCHEMA)
        _numbers(response, model_input)
        passed.append(Check.NUMBERS)
        _refs(response, model_input)
        passed.append(Check.REFS)
        _policy(response, policy)
        passed.append(Check.POLICY)
    except _RejectedError as rejected:
        return Verdict(None, rejected.failure, tuple(passed))
    return Verdict(response, None, tuple(passed))
