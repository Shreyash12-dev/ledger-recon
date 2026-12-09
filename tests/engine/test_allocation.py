"""Allocation: greedy splitting and the two conservation invariants.

1. For any record, the allocations across all groups on a leg never exceed its
   own amount, and never take the opposite sign.
2. For any grouping-stage group, the residual after allocation is within the
   grouping tolerance, and is the residual the group states.
"""

from engine_factories import RULES, gateway, ledger, payout, with_grouping

from recon.engine.allocation import (
    Slot,
    ViolationKind,
    allocate_greedy,
    check_allocations,
    grouping_tolerance,
)
from recon.engine.model import Group, Leg, Member, RecordType, Role, Stage, make_group
from recon.engine.records import Records

# 2 per member, 5.00 in all: written here so the arithmetic below can be checked by hand.
RULES_HERE = with_grouping(RULES, per_member=2, total=500)
GW, PO = RecordType.GATEWAY_TXN, RecordType.PAYOUT
P = Role.PRINCIPAL


def gw_key(payment: str) -> str:
    return f"gw:razorpay:{payment}"


def po_key(utr: str) -> str:
    return f"payout:razorpay:{utr}"


# --- tolerance ---------------------------------------------------------------------


def test_grouping_tolerance_scales_with_members_up_to_the_total() -> None:
    assert grouping_tolerance(RULES_HERE, 1) == 2
    assert grouping_tolerance(RULES_HERE, 10) == 20
    assert grouping_tolerance(RULES_HERE, 400) == 500


# --- greedy allocation --------------------------------------------------------------


def test_greedy_fills_slots_in_natural_key_order_whatever_order_they_arrive_in() -> None:
    split = allocate_greedy(
        -100, [Slot("payout:b", -30), Slot("payout:a", -50), Slot("payout:c", -40)], 0
    )
    assert split.allocations == (("payout:a", -50), ("payout:b", -30), ("payout:c", -20))
    assert split.remaining_minor == 0


def test_greedy_stops_once_the_residual_is_within_tolerance() -> None:
    split = allocate_greedy(100, [Slot("a", 99), Slot("b", 50)], 2)
    assert split.allocations == (("a", 99),)
    assert split.remaining_minor == 1


def test_greedy_never_offsets_opposite_signs() -> None:
    split = allocate_greedy(-100, [Slot("a", 50), Slot("b", -100)], 0)
    assert split.allocations == (("b", -100),)


def test_greedy_reports_what_it_could_not_place() -> None:
    split = allocate_greedy(-100, [Slot("a", -30)], 0)
    assert split.allocations == (("a", -30),)
    assert split.remaining_minor == -70


def test_greedy_ignores_empty_slots() -> None:
    split = allocate_greedy(100, [Slot("a", 0), Slot("b", 100)], 0)
    assert split.allocations == (("b", 100),)


# --- the invariants -----------------------------------------------------------------


def grouped(members: list[Member], residual: int, leg: Leg = Leg.GATEWAY_PAYOUT) -> Group:
    return make_group(
        leg, Stage.GROUPING, RULES_HERE, members, residual_minor=residual, confidence_permille=700
    )


REFUND = gateway("rfnd_1", -100_000, fee=0, tax=0)
TXN_A = gateway("pay_a", 500_000, fee=0, tax=0, payout_ref="utr_a")
TXN_B = gateway("pay_b", 300_000, fee=0, tax=0, payout_ref="utr_b")
PAYOUT_A = payout("utr_a", 500_000, net=440_000)
PAYOUT_B = payout("utr_b", 300_000, net=260_000)
RECORDS = Records(gateway=(REFUND, TXN_A, TXN_B), payouts=(PAYOUT_A, PAYOUT_B))


def split_groups(part_a: int, part_b: int) -> list[Group]:
    """Each payout with its own capture and a part of the refund."""
    return [
        grouped(
            [
                Member(PO, po_key("utr_a"), P, 440_000),
                Member(GW, gw_key("pay_a"), P, 500_000),
                Member(GW, gw_key("rfnd_1"), P, part_a),
            ],
            residual=440_000 - 500_000 - part_a,
        ),
        grouped(
            [
                Member(PO, po_key("utr_b"), P, 260_000),
                Member(GW, gw_key("pay_b"), P, 300_000),
                Member(GW, gw_key("rfnd_1"), P, part_b),
            ],
            residual=260_000 - 300_000 - part_b,
        ),
    ]


def test_a_refund_split_exactly_across_two_payouts_breaks_nothing() -> None:
    assert check_allocations(split_groups(-60_000, -40_000), RECORDS, RULES_HERE) == ()


def test_allocating_more_than_a_record_holds_is_caught() -> None:
    # -60,000 and -60,000 is -120,000 of a -100,000 refund.
    violations = check_allocations(split_groups(-60_000, -60_000), RECORDS, RULES_HERE)
    over = [v for v in violations if v.kind is ViolationKind.OVER_ALLOCATED]
    assert [v.subject for v in over] == [gw_key("rfnd_1")]
    assert over[0].detail["allocated_minor"] == -120_000
    assert over[0].detail["amount_minor"] == -100_000


def test_allocating_against_a_records_sign_is_caught() -> None:
    # -110,000 and +10,000 sum to the refund, but a refund is never a credit.
    violations = check_allocations(split_groups(-110_000, 10_000), RECORDS, RULES_HERE)
    assert ViolationKind.OVER_ALLOCATED in {v.kind for v in violations}


def test_the_same_record_on_two_legs_is_counted_per_leg() -> None:
    # A capture's gross on ledger_gateway and its net on gateway_payout are
    # different allocations of different amounts; neither exhausts the other.
    capture = gateway("pay_1", 1_000_000, payout_ref="utr_1")
    a_payout = payout("utr_1", 1_000_000, net=capture.net_minor)
    ledger_leg = make_group(
        Leg.LEDGER_GATEWAY,
        Stage.EXACT,
        RULES_HERE,
        [
            Member(RecordType.LEDGER, "ledger:internal:le_1", P, 1_000_000),
            Member(GW, capture.natural_key, P, 1_000_000),
            Member(GW, capture.natural_key, Role.FEE, capture.fee_minor),
            Member(GW, capture.natural_key, Role.TAX, capture.tax_minor),
        ],
        residual_minor=0,
        confidence_permille=1000,
    )
    payout_leg = grouped(
        [
            Member(PO, a_payout.natural_key, P, a_payout.net_minor),
            Member(GW, capture.natural_key, P, capture.net_minor),
        ],
        residual=0,
    )
    records = Records(ledger=(ledger("le_1", 1_000_000),), gateway=(capture,), payouts=(a_payout,))
    assert check_allocations([ledger_leg, payout_leg], records, RULES_HERE) == ()


def test_a_residual_outside_the_grouping_tolerance_is_caught() -> None:
    # Two principal members on the right, so the tolerance is 2 x 2 = 4.
    group = grouped(
        [
            Member(PO, po_key("utr_a"), P, 440_000),
            Member(GW, gw_key("pay_a"), P, 439_995),
        ],
        residual=5,
    )
    capture = gateway("pay_a", 439_995, fee=0, tax=0, payout_ref="utr_a")
    records = Records(gateway=(capture,), payouts=(PAYOUT_A,))
    (violation,) = check_allocations([group], records, RULES_HERE)
    assert violation.kind is ViolationKind.RESIDUAL_OUTSIDE_TOLERANCE
    assert violation.detail == {"residual_minor": 5, "tolerance_minor": 2}


def test_a_group_whose_stated_residual_is_not_its_members_residual_is_caught() -> None:
    group = grouped(
        [Member(PO, po_key("utr_a"), P, 440_000), Member(GW, gw_key("pay_a"), P, 440_000)],
        residual=1,
    )
    capture = gateway("pay_a", 440_000, fee=0, tax=0, payout_ref="utr_a")
    records = Records(gateway=(capture,), payouts=(PAYOUT_A,))
    (violation,) = check_allocations([group], records, RULES_HERE)
    assert violation.kind is ViolationKind.RESIDUAL_MISSTATED


def test_a_member_naming_no_known_record_is_caught() -> None:
    group = grouped(
        [Member(PO, po_key("utr_a"), P, 440_000), Member(GW, gw_key("ghost"), P, 440_000)],
        residual=0,
    )
    violations = check_allocations([group], Records(payouts=(PAYOUT_A,)), RULES_HERE)
    assert [(v.kind, v.subject) for v in violations] == [
        (ViolationKind.UNKNOWN_RECORD, gw_key("ghost"))
    ]
