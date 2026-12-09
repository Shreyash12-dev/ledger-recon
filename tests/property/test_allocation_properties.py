"""The allocation invariant holds for any input, not just the ones we thought of.

Random payouts, transactions declaring them or not, refunds with no payout,
payout nets that agree, nearly agree, or do not: whatever the grouping stage
makes of them, no record is ever allocated beyond its own amount or against its
sign, and no group's residual leaves the grouping tolerance.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from recon.engine.allocation import Slot, allocate_greedy, check_allocations
from recon.engine.cascade import run_cascade
from recon.engine.records import GatewayRecord, PayoutRecord, Records
from recon.engine.stage_grouping import SearchLimits, match_grouping
from recon.money import fits_within, total, within
from recon.rules.loader import load_rule_set

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)
# 12:00 IST on 1 December settles on 3 December under the rule file.
NOON = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
CREDIT_DAY = date(2026, 12, 3)
LIMITS = SearchLimits(max_states=5_000, max_steps=50_000)

amounts = st.integers(min_value=-500_000, max_value=500_000).filter(bool)


def txn(index: int, amount: int, ref: str | None, late: bool) -> GatewayRecord:
    return GatewayRecord(
        natural_key=f"gw:razorpay:pay_{index:03}",
        payment_id=f"pay_{index:03}",
        gross_minor=amount,
        fee_minor=0,
        tax_minor=0,
        net_minor=amount,
        currency="INR",
        settle_currency="INR",
        event_type="capture" if amount > 0 else "refund",
        captured_at=NOON + timedelta(days=1 if late else 0),
        payout_ref=ref,
    )


def a_payout(utr: str, net: int) -> PayoutRecord:
    return PayoutRecord(
        natural_key=f"payout:razorpay:{utr}",
        payout_ref=utr,
        gross_minor=net,
        fee_minor=0,
        tax_minor=0,
        adjustment_minor=0,
        net_minor=net,
        currency="INR",
        initiated_at=NOON + timedelta(days=2),
        expected_credit_date=CREDIT_DAY,
    )


@st.composite
def days(draw: st.DrawFn) -> Records:
    """Up to three payouts over up to 20 transactions, some declared, some not."""
    payout_count = draw(st.integers(min_value=1, max_value=3))
    utrs = [f"utr_{i}" for i in range(payout_count)]
    txns = []
    for index in range(draw(st.integers(min_value=0, max_value=20))):
        ref = draw(st.sampled_from([None, *utrs, "utr_unknown"]))
        txns.append(txn(index, draw(amounts), ref, late=draw(st.booleans())))
    payouts = []
    for utr in utrs:
        declared = total(*(t.net_minor for t in txns if t.payout_ref == utr))
        # Exact, off by a little, off by a split part, or anything at all.
        offset = draw(
            st.one_of(
                st.just(0),
                st.integers(min_value=-600, max_value=600),
                st.sampled_from([t.net_minor for t in txns if t.payout_ref is None] or [0]),
                amounts,
            )
        )
        payouts.append(a_payout(utr, declared + offset))
    return Records(gateway=tuple(txns), payouts=tuple(payouts))


@settings(max_examples=300, deadline=None)
@given(days())
def test_grouping_never_breaks_the_allocation_invariant(records: Records) -> None:
    result = match_grouping(records.payouts, records.gateway, RULES, LIMITS)
    assert check_allocations(result.groups, records, RULES) == ()


@settings(max_examples=100, deadline=None)
@given(days(), st.integers(min_value=0, max_value=2**32))
def test_grouping_does_not_depend_on_input_order(records: Records, seed: int) -> None:
    first = match_grouping(records.payouts, records.gateway, RULES, LIMITS)
    rng = random.Random(seed)  # noqa: S311 -- a reproducible draw
    payouts, txns = list(records.payouts), list(records.gateway)
    rng.shuffle(payouts)
    rng.shuffle(txns)
    again = match_grouping(payouts, txns, RULES, LIMITS)
    assert [g.fingerprint for g in again.groups] == [g.fingerprint for g in first.groups]
    assert again.evidence == first.evidence


@settings(max_examples=100, deadline=None)
@given(days())
def test_the_cascade_never_breaks_the_allocation_invariant(records: Records) -> None:
    assert check_allocations(run_cascade(records, RULES).groups, records, RULES) == ()


@given(
    amounts,
    st.lists(st.tuples(st.text("abcdef", min_size=1, max_size=4), amounts), max_size=8,
             unique_by=lambda slot: slot[0]),
    st.integers(min_value=0, max_value=1_000),
)  # fmt: skip
def test_greedy_allocation_conserves_the_whole(
    whole: int, slots: list[tuple[str, int]], tolerance: int
) -> None:
    capacity = dict(slots)
    split = allocate_greedy(whole, [Slot(key, amount) for key, amount in slots], tolerance)
    allocated = [amount for _, amount in split.allocations]
    assert total(*allocated, split.remaining_minor) == whole
    assert fits_within(total(*allocated), whole)
    keys = [key for key, _ in split.allocations]
    assert keys == sorted(set(keys))  # natural-key order, each slot at most once
    for key, amount in split.allocations:
        assert amount != 0
        assert fits_within(amount, capacity[key])
    # It stops short of tolerance only when every slot of the whole's sign is used up.
    if not within(split.remaining_minor, 0, tolerance):
        usable = {k: a for k, a in slots if a != 0 and fits_within(a, whole)}
        assert dict(split.allocations) == usable
