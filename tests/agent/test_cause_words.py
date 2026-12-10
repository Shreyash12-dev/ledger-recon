"""An explanation names no cause code but its own.

UNCLASSIFIED (no signature held, the model could not settle on one) and
UNIDENTIFIED (a bank debit nobody can attribute) are different causes. A reader
who sees one in the words and the other in ``cause`` cannot tell which the
model meant, so a response that does that is outside the contract.

Codes are read as whole upper-case tokens: "fee" in prose is a word, not the
cause FEE, and FEE_TAX does not name FEE.
"""

from __future__ import annotations

import json
import re
from itertools import permutations

import pytest
from agent_factories import FIXTURES, POLICY, ambiguous_break, response

from recon.agent.contract import ProposedAction
from recon.agent.validate import Check, validate
from recon.rules.schema import Cause

# Independent of the implementation on purpose: the sweep below must not share its bug.
_CODE = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z_]*[A-Z](?![A-Za-z0-9_])")
CODES = frozenset(c.value for c in Cause)


def foreign_codes(text: str, cause: str) -> set[str]:
    return {code for code in _CODE.findall(text) if code in CODES and code != cause}


def answer(cause: Cause, explanation: str, uncertain_about: str | None = None) -> str:
    """A response for ``cause`` that the policy permits, with ``explanation`` as its words."""
    assert POLICY.permits(cause, ProposedAction.INVESTIGATE)
    return response(
        cause=cause.value,
        proposed_action=ProposedAction.INVESTIGATE.value,
        action_params={},
        explanation=explanation,
        uncertain_about=uncertain_about,
    )


def check_failed(text: str) -> Check | None:
    verdict = validate(text, ambiguous_break(), POLICY)
    return None if verdict.failure is None else verdict.failure.check


def test_unclassified_explained_as_unidentified_is_rejected() -> None:
    text = response(explanation="An UNIDENTIFIED debit of 1,134.37.")
    verdict = validate(text, ambiguous_break(), POLICY)
    assert verdict.failure is not None
    assert verdict.failure.check is Check.SCHEMA
    assert "UNIDENTIFIED" in verdict.failure.reason
    assert "UNCLASSIFIED" in verdict.failure.reason


def test_unidentified_explained_as_unclassified_is_rejected() -> None:
    text = answer(Cause.UNIDENTIFIED, "The debit of 1,134.37 is UNCLASSIFIED.")
    assert check_failed(text) is Check.SCHEMA


@pytest.mark.parametrize(("own", "other"), list(permutations(Cause, 2)), ids=str)
def test_naming_any_other_cause_is_rejected(own: Cause, other: Cause) -> None:
    text = answer(own, f"Not a {other.value} break; the tolerance stage found 2 candidates.")
    assert check_failed(text) is Check.SCHEMA


def test_another_cause_in_uncertain_about_is_rejected_too() -> None:
    text = response(uncertain_about="whether this is really a DUPLICATE")
    assert check_failed(text) is Check.SCHEMA


@pytest.mark.parametrize(
    "explanation",
    [
        "UNCLASSIFIED: the tolerance stage found 2 candidates for each row.",  # its own code
        "The gateway fee and tax leave a net of 1107.60; the rows may be a duplicate.",  # prose
        "Timing, rounding or an unidentified debit are all ruled out in words, not codes.",
    ],
)
def test_its_own_code_and_ordinary_words_pass(explanation: str) -> None:
    assert check_failed(response(explanation=explanation)) is None


def test_a_longer_code_does_not_name_the_shorter_one_inside_it() -> None:
    text = answer(Cause.FEE_TAX, "FEE_TAX: the gateway kept 22.69 and 4.08.")
    assert check_failed(text) is not Check.SCHEMA


# --- every explanation the suite holds ------------------------------------------------------


def stored_answers() -> list[tuple[str, dict[str, str]]]:
    found = [("agent_factories.response", json.loads(response()))]
    for path in sorted(FIXTURES.glob("*.json")):
        found.append((path.name, json.loads(json.loads(path.read_text("utf-8"))["text"])))
    return found


@pytest.mark.parametrize(("name", "body"), stored_answers(), ids=lambda v: str(v)[:24])
def test_no_stored_explanation_names_a_cause_code_that_is_not_its_own(
    name: str, body: dict[str, str]
) -> None:
    words = " ".join(filter(None, (body["explanation"], body.get("uncertain_about"))))
    assert not foreign_codes(words, body["cause"]), name


def test_the_sweep_has_something_to_sweep() -> None:
    assert len(stored_answers()) >= 3  # the factory answer and both checked-in fixtures
