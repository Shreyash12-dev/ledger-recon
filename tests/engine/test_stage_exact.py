"""Stage 1: an identifier on both sides, and amounts that agree with the rule file."""

import random

from engine_factories import RULES, bank, gateway, ledger, payout, with_tolerances

from recon.engine.legs import LEDGER_GATEWAY, PAYOUT_BANK
from recon.engine.model import EvidenceKind, Group, Member, RecordType, Role, Stage
from recon.engine.stage_exact import match_exact
from recon.rules.fees import expected_settlement

LE = RecordType.LEDGER
GW = RecordType.GATEWAY_TXN


def only(groups: tuple[Group, ...]) -> Group:
    assert len(groups) == 1, groups
    return groups[0]


def members(group: Group) -> set[tuple[RecordType, str, Role, int]]:
    return {(m.record_type, m.natural_key, m.role, m.allocated_minor) for m in group.members}


# --- ledger to gateway ------------------------------------------------------------


def test_one_id_on_both_sides_with_the_expected_settlement_matches() -> None:
    result = match_exact(
        LEDGER_GATEWAY, [ledger("le_1", 100_000, ref="pay_1")], [gateway("pay_1", 100_000)], RULES
    )
    group = only(result.groups)
    expected = expected_settlement(100_000, "upi", "domestic", RULES)
    assert members(group) == {
        (LE, "ledger:internal:le_1", Role.PRINCIPAL, 100_000),
        (GW, "gw:razorpay:pay_1", Role.PRINCIPAL, 100_000),
        (GW, "gw:razorpay:pay_1", Role.FEE, expected.fee),
        (GW, "gw:razorpay:pay_1", Role.TAX, expected.tax),
    }
    assert group.stage is Stage.EXACT
    assert group.residual_minor == 0
    assert group.status == "matched"
    assert group.rule_version == RULES.rule_set.version
    assert group.rule_set_id == RULES.rule_set.id
    assert result.left_rest == ()
    assert result.right_rest == ()
    assert result.evidence == ()


def test_fee_and_tax_members_are_separate_rows_of_the_gateway_record() -> None:
    result = match_exact(
        LEDGER_GATEWAY, [ledger("le_1", 34_950, ref="pay_1")], [gateway("pay_1", 34_950)], RULES
    )
    roles = sorted(m.role for m in only(result.groups).members if m.record_type is GW)
    assert roles == sorted([Role.PRINCIPAL, Role.FEE, Role.TAX])


def rejected(left: list[object], right: list[object], rules: object = RULES) -> None:
    """Assert nothing matched and every record is linked, left and explained."""
    result = match_exact(LEDGER_GATEWAY, left, right, rules)  # type: ignore[arg-type]
    assert result.groups == ()
    keys = {r.natural_key for r in (*left, *right)}  # type: ignore[attr-defined]
    assert result.linked == keys
    assert {r.natural_key for r in (*result.left_rest, *result.right_rest)} == keys
    assert result.evidence
    assert all(set(e.subjects) <= keys for e in result.evidence)


def test_a_gateway_line_reporting_no_fee_is_not_matched() -> None:
    # FEE: net is gross less the fee, but the line says fee 0 and tax 0.
    expected = expected_settlement(100_000, "upi", "domestic", RULES)
    line = gateway("pay_1", 100_000, fee=0, tax=0, net=100_000 - expected.fee)
    rejected([ledger("le_1", 100_000, ref="pay_1")], [line])


def test_unreported_tax_is_not_matched_even_though_net_agrees() -> None:
    # FEE_TAX: tax was withheld (net is right) but the line reports it as 0.
    expected = expected_settlement(100_000, "upi", "domestic", RULES)
    line = gateway("pay_1", 100_000, tax=0, net=expected.net)
    rejected([ledger("le_1", 100_000, ref="pay_1")], [line])


def test_a_one_paisa_rounding_difference_is_not_matched_at_zero_tolerance() -> None:
    expected = expected_settlement(34_950, "upi", "domestic", RULES)
    line = gateway("pay_1", 34_950, tax=expected.tax - 1)
    rejected([ledger("le_1", 34_950, ref="pay_1")], [line])
    result = match_exact(LEDGER_GATEWAY, [ledger("le_1", 34_950, ref="pay_1")], [line], RULES)
    assert [e.kind for e in result.evidence] == [EvidenceKind.AMOUNT_DISAGREES]


def test_the_exact_tolerance_comes_from_the_rule_file() -> None:
    expected = expected_settlement(34_950, "upi", "domestic", RULES)
    line = gateway("pay_1", 34_950, tax=expected.tax - 1)
    loose = with_tolerances(exact_minor=1)
    result = match_exact(LEDGER_GATEWAY, [ledger("le_1", 34_950, ref="pay_1")], [line], loose)
    assert len(result.groups) == 1


def test_ledger_amount_that_differs_from_gross_is_not_matched() -> None:
    rejected([ledger("le_1", 100_001, ref="pay_1")], [gateway("pay_1", 100_000)])


def test_two_ledger_rows_sharing_one_payment_id_match_neither() -> None:
    # DUPLICATE: which of the two is real is not the engine's guess to make.
    left = [ledger("le_1", 100_000, ref="pay_1"), ledger("le_2", 100_000, ref="pay_1")]
    rejected(left, [gateway("pay_1", 100_000)])
    result = match_exact(LEDGER_GATEWAY, left, [gateway("pay_1", 100_000)], RULES)
    (evidence,) = result.evidence
    assert evidence.kind is EvidenceKind.AMBIGUOUS_IDENTIFIER
    assert evidence.subjects == (
        "gw:razorpay:pay_1",
        "ledger:internal:le_1",
        "ledger:internal:le_2",
    )


def test_a_refund_has_no_expected_settlement_and_is_left_for_later() -> None:
    left = [ledger("le_1", -5_000, ref="rfnd_1", event="refund")]
    right = [gateway("rfnd_1", -5_000, fee=0, tax=0, event="refund")]
    rejected(left, right)
    result = match_exact(LEDGER_GATEWAY, left, right, RULES)
    assert [e.kind for e in result.evidence] == [EvidenceKind.NO_EXPECTATION]


def test_event_types_must_agree() -> None:
    rejected(
        [ledger("le_1", 100_000, ref="pay_1", event="adjustment")], [gateway("pay_1", 100_000)]
    )


def test_currencies_must_agree() -> None:
    rejected(
        [ledger("le_1", 100_000, ref="pay_1", currency="USD")],
        [gateway("pay_1", 100_000)],
    )


def test_a_record_without_an_identifier_is_left_and_not_linked() -> None:
    result = match_exact(
        LEDGER_GATEWAY, [ledger("le_1", 100_000)], [gateway("pay_1", 100_000)], RULES
    )
    assert result.groups == ()
    assert result.linked == frozenset()
    assert len(result.left_rest) == len(result.right_rest) == 1
    assert result.evidence == ()


def test_an_identifier_with_no_counterpart_is_left_and_not_linked() -> None:
    result = match_exact(
        LEDGER_GATEWAY, [ledger("le_1", 100_000, ref="pay_x")], [gateway("pay_1", 100_000)], RULES
    )
    assert result.groups == ()
    assert result.linked == frozenset()


# --- FX: the ledger books card-currency units at its own rate ----------------------


def fx_pair(book_rate: int | None, units: int = 39_370) -> tuple[object, object]:
    left = ledger(
        "le_1", units, ref="pay_1", currency="USD", rate=book_rate,
        instrument="card", scope="international",
    )  # fmt: skip
    right = gateway(
        "pay_1", 3_480_308, currency="USD", settle_currency="INR", rate=884_000,
        instrument="card", scope="international",
    )  # fmt: skip
    return left, right


def test_an_fx_capture_booked_at_the_gateway_rate_matches() -> None:
    left, right = fx_pair(884_000)
    group = only(match_exact(LEDGER_GATEWAY, [left], [right], RULES).groups)  # type: ignore[list-item]
    principals = {
        (m.record_type, m.allocated_minor) for m in group.members if m.role is Role.PRINCIPAL
    }
    # Each record is allocated in its own units: USD for the ledger, INR for the gateway.
    assert principals == {(LE, 39_370), (GW, 3_480_308)}
    assert group.residual_minor == 0


def test_an_fx_capture_booked_at_another_rate_is_not_matched() -> None:
    rejected(list(fx_pair(881_000)[:1]), list(fx_pair(881_000)[1:]))


def test_an_fx_capture_with_no_booked_rate_is_not_matched() -> None:
    rejected(list(fx_pair(None)[:1]), list(fx_pair(None)[1:]))


# --- payout to bank ---------------------------------------------------------------


def test_a_payout_and_a_bank_line_with_one_utr_match() -> None:
    p = payout("utr_1", 5_000_000, fee=100_000, tax=18_000, adjustment=-20_000)
    line = bank("s_1", 4_862_000, utr="utr_1")
    group = only(match_exact(PAYOUT_BANK, [p], [line], RULES).groups)
    assert members(group) == {
        (RecordType.PAYOUT, "payout:razorpay:utr_1", Role.PRINCIPAL, 4_862_000),
        (RecordType.PAYOUT, "payout:razorpay:utr_1", Role.FEE, 100_000),
        (RecordType.PAYOUT, "payout:razorpay:utr_1", Role.TAX, 18_000),
        (RecordType.PAYOUT, "payout:razorpay:utr_1", Role.ADJUSTMENT, -20_000),
        (RecordType.BANK, "bank:hdfc:s_1", Role.PRINCIPAL, 4_862_000),
    }
    assert group.status == "matched"


def test_a_bank_credit_that_differs_from_the_payout_net_is_not_matched() -> None:
    result = match_exact(
        PAYOUT_BANK, [payout("utr_1", 5_000_000)], [bank("s_1", 4_999_999, utr="utr_1")], RULES
    )
    assert result.groups == ()
    assert [e.kind for e in result.evidence] == [EvidenceKind.AMOUNT_DISAGREES]


def test_a_payout_whose_parts_do_not_add_up_is_not_matched() -> None:
    broken = payout("utr_1", 5_000_000, fee=100_000, net=4_950_000)
    result = match_exact(PAYOUT_BANK, [broken], [bank("s_1", 4_950_000, utr="utr_1")], RULES)
    assert result.groups == ()


def test_two_bank_lines_with_one_utr_match_neither() -> None:
    lines = [bank("s_1", 2_500_000, utr="utr_1"), bank("s_2", 2_500_000, utr="utr_1")]
    result = match_exact(PAYOUT_BANK, [payout("utr_1", 5_000_000)], lines, RULES)
    assert result.groups == ()
    assert [e.kind for e in result.evidence] == [EvidenceKind.AMBIGUOUS_IDENTIFIER]


# --- determinism -------------------------------------------------------------------


def test_input_order_does_not_change_the_result() -> None:
    left = [ledger(f"le_{n:03d}", 10_000 + n, ref=f"pay_{n:03d}") for n in range(60)]
    left += [ledger("le_dup", 10_007, ref="pay_007")]
    right = [gateway(f"pay_{n:03d}", 10_000 + n) for n in range(60)]
    first = match_exact(LEDGER_GATEWAY, left, right, RULES)
    rng = random.Random(11)  # noqa: S311 -- a reproducible shuffle
    for _ in range(5):
        rng.shuffle(left)
        rng.shuffle(right)
        assert match_exact(LEDGER_GATEWAY, left, right, RULES) == first


def test_members_are_stored_in_a_fixed_order() -> None:
    group = only(
        match_exact(
            LEDGER_GATEWAY, [ledger("le_1", 100_000, ref="pay_1")], [gateway("pay_1", 100_000)],
            RULES,
        ).groups
    )  # fmt: skip
    ordered: list[Member] = sorted(group.members, key=lambda m: (m.natural_key, m.role.value))
    assert list(group.members) == ordered
