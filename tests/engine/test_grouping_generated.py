"""Grouping on generated hard days, checked against the generator's ground truth.

On a hard day every settled transaction names its payout, and each split
refund names none: the generator deducts it from two payouts and records the
true split in ``labels.json``.
"""

from __future__ import annotations

from collections import defaultdict

import pytest
from engine_factories import RULES
from generated_days import GeneratedDay, generate

from recon.engine.allocation import check_allocations, grouping_tolerance
from recon.engine.cascade import CascadeResult, run_cascade
from recon.engine.model import EvidenceKind, Group, Leg, RecordType, Stage
from recon.money import total


@pytest.fixture(scope="module")
def day_of_400s(tmp_path_factory: pytest.TempPathFactory) -> GeneratedDay:
    """1,600 transactions: four payouts of 400, three refunds split across them."""
    return generate(tmp_path_factory.mktemp("hard_400"), "hard", txns=1_600)


@pytest.fixture(scope="module")
def one_split(tmp_path_factory: pytest.TempPathFactory) -> GeneratedDay:
    """The same day with a single split refund, so its true split is recoverable."""
    return generate(
        tmp_path_factory.mktemp("hard_one_split"), "hard", txns=1_600,
        causes=["REFUND_PARTIAL=1"],
    )  # fmt: skip


def payout_groups(result: CascadeResult) -> dict[str, Group]:
    """Gateway-to-payout groups by the payout they explain."""
    groups: dict[str, Group] = {}
    for group in result.groups:
        if group.leg is Leg.GATEWAY_PAYOUT:
            (key,) = [m.natural_key for m in group.members if m.record_type is RecordType.PAYOUT]
            groups[key] = group
    return groups


def split_refunds(day: GeneratedDay) -> dict[str, dict[str, int]]:
    """{refund key: {payout key: allocated}} from the labels."""
    return {
        next(k for k in a["subjects"] if k.startswith("gw:")): {
            part["payout"]: part["allocated_minor"] for part in a["detail"]["split"]
        }
        for a in day.labels["anomalies"]
        if a["cause"] == "REFUND_PARTIAL" and "split" in a["detail"]
    }


def refund_rows(result: CascadeResult, refund: str) -> dict[str, int]:
    return {
        payout: member.allocated_minor
        for payout, group in payout_groups(result).items()
        for member in group.members
        if member.natural_key == refund
    }


def test_a_payout_covering_400_transactions_is_matched_within_tolerance(
    day_of_400s: GeneratedDay,
) -> None:
    result = run_cascade(day_of_400s.records, RULES)
    groups = payout_groups(result)
    assert len(groups) == len(day_of_400s.records.payouts) == 4
    declared: dict[str, set[str]] = defaultdict(set)
    for record in day_of_400s.records.gateway:
        if record.payout_ref:
            declared[f"payout:razorpay:{record.payout_ref}"].add(record.natural_key)
    for key, group in groups.items():
        assert group.stage is Stage.GROUPING
        members = {m.natural_key for m in group.members if m.record_type is RecordType.GATEWAY_TXN}
        # Every transaction that names the payout is in it, and nothing that names another.
        assert declared[key] <= members
        assert len(declared[key]) == 400
        extras = members - declared[key]
        assert all(k in split_refunds(day_of_400s) for k in extras)
        assert abs(group.residual_minor) <= grouping_tolerance(RULES, len(members))


def test_a_refund_split_across_two_payouts_is_two_rows_summing_to_the_refund(
    one_split: GeneratedDay,
) -> None:
    ((refund, truth),) = split_refunds(one_split).items()
    result = run_cascade(one_split.records, RULES)
    rows = refund_rows(result, refund)
    assert len(rows) == 2
    assert rows == truth
    net = next(r.net_minor for r in one_split.records.gateway if r.natural_key == refund)
    assert total(*rows.values()) == net


def test_several_split_refunds_are_each_allocated_in_full(day_of_400s: GeneratedDay) -> None:
    # With three refunds and four gaps the true split is not recoverable from
    # amounts alone. Allocation by order still conserves every refund, and says so.
    refunds = split_refunds(day_of_400s)
    assert len(refunds) == 3
    nets = {r.natural_key: r.net_minor for r in day_of_400s.records.gateway}
    result = run_cascade(day_of_400s.records, RULES)
    for refund in refunds:
        assert total(*refund_rows(result, refund).values()) == nets[refund]
    by_order = [e for e in result.evidence if e.kind is EvidenceKind.SPLIT_BY_ORDER]
    assert [set(e.subjects) for e in by_order] == [set(refunds)]


@pytest.mark.parametrize("fixture", ["day_of_400s", "one_split"])
def test_the_whole_cascade_keeps_both_allocation_invariants(
    fixture: str, request: pytest.FixtureRequest
) -> None:
    day: GeneratedDay = request.getfixturevalue(fixture)
    result = run_cascade(day.records, RULES)
    assert check_allocations(result.groups, day.records, RULES) == ()


def test_unsettled_captures_are_not_pulled_into_a_payout(day_of_400s: GeneratedDay) -> None:
    # Captures after the cutoff name no payout and belong to the next cycle.
    late = {
        r.natural_key
        for r in day_of_400s.records.gateway
        if not r.payout_ref and r.event_type == "capture"
    }
    assert late
    result = run_cascade(day_of_400s.records, RULES)
    grouped = {m.natural_key for g in payout_groups(result).values() for m in g.members}
    assert not late & grouped
