"""The response validator: four checks, in order, and the first that fails is the answer.

1. schema parse; 2. every number in the words is in the evidence; 3. every
reference is in the input; 4. the action is permitted for the cause by policy.
"""

from __future__ import annotations

import json

import pytest
from agent_factories import GW_A, LEDGER_A, POLICY, ambiguous_break, response

from recon.agent.contract import ProposedAction
from recon.agent.validate import Check, grounded_numbers, numbers_in, validate
from recon.rules.schema import Cause


def failed_check(text: str) -> Check | None:
    verdict = validate(text, ambiguous_break(), POLICY)
    return None if verdict.failure is None else verdict.failure.check


def test_a_grounded_response_passes_every_check() -> None:
    verdict = validate(response(), ambiguous_break(), POLICY)
    assert verdict.failure is None
    assert verdict.response is not None
    assert verdict.response.proposed_action is ProposedAction.MANUAL_MATCH
    assert verdict.passed == (Check.SCHEMA, Check.NUMBERS, Check.REFS, Check.POLICY)


# --- 1. schema -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "not json at all",
        "",
        response(cause="GREMLINS"),
        response(proposed_action="approve"),
        response(proposed_action="post_journal"),
        response(confidence_permille=0.82),
        response(confidence_permille="400"),
        response(confidence_permille=1001),
        response(evidence_refs=[]),
        response(action_params={"pairs": []}),
        response(action_params={"pairs": [{"ledger_ref": LEDGER_A}]}),
        response(proposed_action="investigate", action_params={"note": "approve it"}),
        response(proposed_action="investigate", action_params={"fee_minor": 150000}),
    ],
)
def test_anything_outside_the_contract_fails_the_schema_check(text: str) -> None:
    assert failed_check(text) is Check.SCHEMA


def test_fields_outside_the_contract_are_dropped_not_kept() -> None:
    body = json.loads(response())
    body["approved"] = True
    verdict = validate(json.dumps(body), ambiguous_break(), POLICY)
    assert verdict.failure is None
    assert verdict.response is not None
    assert "approved" not in verdict.response.model_dump()


# --- 2. numbers ------------------------------------------------------------------------------


def test_a_number_absent_from_the_evidence_is_rejected() -> None:
    text = response(explanation="The ledger is 1,134.37 but the bank shows 1,200.00.")
    verdict = validate(text, ambiguous_break(), POLICY)
    assert verdict.failure is not None
    assert verdict.failure.check is Check.NUMBERS
    assert "1200" in verdict.failure.reason


def test_a_number_in_uncertain_about_is_held_to_the_same_standard() -> None:
    assert failed_check(response(uncertain_about="perhaps a 3 percent fee")) is Check.NUMBERS


@pytest.mark.parametrize(
    "explanation",
    [
        "A shortfall of 1,134.37 on two rows.",  # the break amount, in major units
        "A shortfall of 1134.37.",
        "A difference of -1,134.37.",  # the sign is the reader's, the digits the engine's
        "Minor units: 113437.",
        "The gateway net is 1107.60, or 1,107.6.",  # trailing zeros are not a new number
        "The statement ends 2026-12-08.",
        f"See {LEDGER_A} and {GW_A}.",  # ids carry digits of their own
        "Each row had 2 candidates; the floor is 100.",
    ],
)
def test_numbers_that_are_in_the_evidence_pass(explanation: str) -> None:
    assert failed_check(response(explanation=explanation)) is None


def test_indian_digit_grouping_is_the_same_number() -> None:
    assert numbers_in("a total of 1,13,437 paise") == ["113437"]


def test_numbers_are_read_whole_not_digit_by_digit() -> None:
    assert numbers_in("1,134.37 and 22.69, then 7.") == ["1134.37", "22.69", "7"]


def test_the_grounded_set_has_amounts_in_both_units_and_no_hash_digits() -> None:
    allowed = grounded_numbers(ambiguous_break())
    assert {"113437", "1134.37", "1107.6", "2", "100"} <= allowed
    assert "1200" not in allowed
    assert "5597" not in allowed  # digits inside the config hash are not evidence


# --- 3. references ---------------------------------------------------------------------------


def test_an_invented_evidence_ref_is_rejected() -> None:
    text = response(evidence_refs=[LEDGER_A, "gw:razorpay:pay_doesnotexist"])
    verdict = validate(text, ambiguous_break(), POLICY)
    assert verdict.failure is not None
    assert verdict.failure.check is Check.REFS
    assert "pay_doesnotexist" in verdict.failure.reason


def test_an_invented_ref_in_the_action_params_is_rejected_too() -> None:
    pairs = [{"ledger_ref": LEDGER_A, "gateway_ref": "gw:razorpay:pay_invented"}]
    assert failed_check(response(action_params={"pairs": pairs})) is Check.REFS


# --- 4. policy -------------------------------------------------------------------------------


def test_auto_absorb_for_a_chargeback_is_rejected_by_policy() -> None:
    text = response(cause="CHARGEBACK", proposed_action="auto_absorb", action_params={})
    verdict = validate(text, ambiguous_break(), POLICY)
    assert verdict.failure is not None
    assert verdict.failure.check is Check.POLICY
    assert "auto_absorb" in verdict.failure.reason
    assert "CHARGEBACK" in verdict.failure.reason


def test_the_policy_check_reads_the_config_not_the_code() -> None:
    assert not POLICY.permits(Cause.CHARGEBACK, ProposedAction.AUTO_ABSORB)
    assert POLICY.permits(Cause.ROUNDING, ProposedAction.AUTO_ABSORB)
    assert POLICY.permits(Cause.CHARGEBACK, ProposedAction.OPEN_DISPUTE_ENTRY)


# --- order -----------------------------------------------------------------------------------


def test_the_checks_run_in_order_and_stop_at_the_first_failure() -> None:
    # Fails numbers, refs and policy at once: numbers is reported, nothing after it ran.
    text = response(
        cause="CHARGEBACK",
        proposed_action="auto_absorb",
        action_params={},
        explanation="A debit of 9,999.99.",
        evidence_refs=["gw:razorpay:pay_invented"],
    )
    verdict = validate(text, ambiguous_break(), POLICY)
    assert verdict.failure is not None
    assert verdict.failure.check is Check.NUMBERS
    assert verdict.passed == (Check.SCHEMA,)
