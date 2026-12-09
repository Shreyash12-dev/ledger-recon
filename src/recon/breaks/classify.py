"""A deterministic classifier: the taxonomy's arithmetic signatures, tried in order of specificity.

Each signature is a test over a ``BreakEvidence`` that either holds, returning a
cause with a confidence and the decomposition that justified it, or fails with a
reason. The most specific signatures come first and the loosest last, so a
general test such as "a small residual" never claims what a precise one would.
The first that holds wins; every one that failed before it is kept, with its
reason, so an analyst can see what was ruled out.

A break matching no signature is UNCLASSIFIED. That is a valid and expected
outcome, not a failure: the engine does not guess a cause its arithmetic cannot
support, and an unexplained amount is still an amount somebody must look at.

Every number here comes from the records or the rule set. Where a signature says
"equals", it means within ``tolerances.exact_id``: the same standard the exact
stage holds an identifier-joined pair to.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from recon.breaks.evidence import BreakEvidence
from recon.clock import format_date, is_after_cutoff, to_local
from recon.engine.model import EvidenceKind, Leg
from recon.engine.records import GatewayRecord, LedgerRecord
from recon.engine.stage_grouping import payout_day
from recon.money import (
    apply_bps,
    convert_bounds,
    gap_outside,
    net_of,
    share_bps,
    total,
    within,
)
from recon.rules.fees import Settlement, SettlementError, expected_chargeback, expected_settlement
from recon.rules.loader import NoFeeRuleError
from recon.rules.schema import Cause, RuleSet
from recon.rules.settlement import credit_date, credit_deadline


class Certainty:
    """How sure a signature is of a cause, in thousandths.

    Arithmetic that closes exactly against rule-derived figures is the surest. A
    signature resting on something being absent (no bank line, no counterpart)
    is less so. UNCLASSIFIED has none.
    """

    ARITHMETIC = 950
    DUPLICATE_UNPAIRED = 850
    CHARGEBACK = 900  # the original capture is outside the files, so unverified
    REFUND_PARTIAL = 900
    TIMING_CUTOFF = 900
    ROUNDING = 900
    TIMING_BANK = 800
    BANK_CHARGE = 800
    UNIDENTIFIED = 700
    UNCLASSIFIED = 0


@dataclass(frozen=True)
class Part:
    """One term of a decomposition. ``*_minor`` values are amounts, ``*_bps`` are rates."""

    name: str
    value: int | str


@dataclass(frozen=True)
class Attempt:
    """A signature that was tested and did not hold, and why."""

    cause: Cause
    reason: str


@dataclass(frozen=True)
class Hit:
    confidence_permille: int
    amount_minor: int  # signed: downstream side less upstream side, or actual less expected
    currency: str
    parts: tuple[Part, ...]


@dataclass(frozen=True)
class Classification:
    cause: Cause
    confidence_permille: int
    amount_minor: int
    currency: str
    decomposition: tuple[Part, ...]
    tried: tuple[Attempt, ...]  # signatures that failed before this one, in the order tried


class SignatureError(Exception):
    """A signature does not hold for this evidence. The message says why."""


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise SignatureError(reason)


def _same(a_minor: int, b_minor: int, rules: RuleSet) -> bool:
    return within(a_minor, b_minor, rules.tolerances.exact_id.amount_minor)


# --- shared pieces ----------------------------------------------------------------------


def _capture_pair(ev: BreakEvidence, rules: RuleSet) -> tuple[LedgerRecord, GatewayRecord]:
    _need(
        len(ev.subjects) == 2 and len(ev.ledger) == 1 and len(ev.gateway) == 1,
        "not exactly one ledger row and one gateway line",
    )
    ledger, gateway = ev.ledger[0], ev.gateway[0]
    _need(
        ledger.event_type == "capture" and gateway.event_type == "capture",
        "not a pair of captures",
    )
    _need(
        ledger.currency == gateway.currency == gateway.settle_currency,
        "the pair is not in one currency",
    )
    _need(
        _same(ledger.amount_minor, gateway.gross_minor, rules),
        "the ledger amount is not the gateway gross",
    )
    return ledger, gateway


def _expected(gateway: GatewayRecord, rules: RuleSet) -> Settlement:
    """What the rules say this line's gross should settle at."""
    try:
        return expected_settlement(gateway.gross_minor, gateway.instrument, gateway.scope, rules)
    except (SettlementError, NoFeeRuleError) as exc:
        raise SignatureError(f"the rules give no expectation for this line: {exc}") from exc


def _unreported(gateway: GatewayRecord) -> int:
    """What the gateway withheld without showing it: gross less reported fee, tax and net."""
    return net_of(gateway.gross_minor, gateway.fee_minor, gateway.tax_minor, gateway.net_minor)


# --- the signatures, most specific first -------------------------------------------------


def _duplicate(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """Two ledger rows share one gateway payment id."""
    by_ref: dict[str, list[LedgerRecord]] = {}
    for row in ev.ledger:
        if row.gateway_ref:
            by_ref.setdefault(row.gateway_ref, []).append(row)
    shared = {ref: rows for ref, rows in by_ref.items() if len(rows) > 1}
    _need(len(shared) == 1, "no one payment id is shared by ledger rows")
    ((ref, rows),) = shared.items()
    ordered = sorted(rows, key=lambda r: (r.occurred_at, r.natural_key))
    kept, extras = ordered[0], ordered[1:]
    _need(
        all(
            r.amount_minor == kept.amount_minor
            and r.event_type == kept.event_type
            and r.currency == kept.currency
            for r in extras
        ),
        "the rows sharing the payment id differ in amount, event or currency",
    )
    paired = len([g for g in ev.gateway if g.payment_id == ref]) == 1
    parts = [Part("payment_id", ref), Part("kept_row", kept.natural_key)]
    for row in extras:  # the redelivery is the later row; the earlier is kept
        parts += [Part("duplicate_row", row.natural_key), Part("duplicate_minor", row.amount_minor)]
    return Hit(
        Certainty.ARITHMETIC if paired else Certainty.DUPLICATE_UNPAIRED,
        net_of(0, *(r.amount_minor for r in extras)),
        kept.currency,
        tuple(parts),
    )


def _chargeback(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """A debit equals a settled capture plus a fixed fee plus tax on that fee."""
    _need(len(ev.subjects) == 1 and len(ev.gateway) == 1, "not a lone gateway line")
    line = ev.gateway[0]
    _need(line.event_type == "chargeback", "the gateway does not call the line a chargeback")
    _need(line.gross_minor < 0, "a chargeback reverses a capture, so its gross is a debit")
    original = net_of(0, line.gross_minor)
    charge = expected_chargeback(original, rules)
    _need(_same(line.fee_minor, charge.fee, rules), "the fee is not the fixed chargeback fee")
    _need(_same(line.tax_minor, charge.tax, rules), "the tax is not the tax on that fee")
    _need(
        _same(line.net_minor, net_of(line.gross_minor, line.fee_minor, line.tax_minor), rules),
        "the net is not the debit less fee and tax",
    )
    in_files = any(
        isinstance(r, GatewayRecord) and r.event_type == "capture" and r.gross_minor == original
        for r in ev.related
    )
    parts = (
        Part("original_capture_minor", original),
        Part("chargeback_fee_minor", charge.fee),
        Part("tax_on_fee_minor", charge.tax),  # tax on the fee, or on the capture if the rule says
        Part("tax_bps_used", charge.tax_bps_used),
        Part("original_capture_in_files", "yes" if in_files else "no"),
    )
    confidence = Certainty.ARITHMETIC if in_files else Certainty.CHARGEBACK
    return Hit(confidence, line.net_minor, line.settle_currency, parts)


def _fx_rate(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """The gross delta equals the units times the rate difference."""
    _need(
        len(ev.subjects) == 2 and len(ev.ledger) == 1 and len(ev.gateway) == 1,
        "not exactly one ledger row and one gateway line",
    )
    ledger, gateway = ev.ledger[0], ev.gateway[0]
    _need(ledger.event_type == gateway.event_type, "the two rows are different events")
    _need(
        ledger.currency == gateway.currency != gateway.settle_currency,
        "not a foreign-currency pair",
    )
    book, conv = ledger.booked_rate_bps, gateway.conv_rate_bps
    if book is None or conv is None:
        raise SignatureError("a rate is missing: the ledger's booked rate or the gateway's")
    _need(book != conv, "the booked rate is the gateway's rate")
    low, high = convert_bounds(ledger.amount_minor, conv)
    _need(
        gap_outside(gateway.gross_minor, low, high) == 0,
        "the gateway gross is not the units at the gateway's own rate",
    )
    booked = apply_bps(ledger.amount_minor, book, rules.fx.rounding)
    delta = net_of(gateway.gross_minor, booked)
    _need(delta != 0, "the booked amount already equals the gross")
    gap = abs(net_of(conv, book))
    _need(gap <= conv, "the rates differ by more than the rate itself")
    relative = share_bps(gap, conv)
    parts = (
        Part("units_minor", ledger.amount_minor),
        Part("gateway_rate_bps", conv),
        Part("book_rate_bps", book),
        Part("gateway_gross_minor", gateway.gross_minor),
        Part("booked_gross_minor", booked),
        Part("rate_difference_bps", relative),
        Part("rate_tolerance_bps", rules.fx.rate_tolerance_bps),
        Part("within_rate_tolerance", "yes" if relative <= rules.fx.rate_tolerance_bps else "no"),
    )
    return Hit(Certainty.ARITHMETIC, delta, gateway.settle_currency, parts)


def _refund_partial(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """A negative amount matching part of an earlier capture, deducted from a payout."""
    refunds = [g for g in ev.gateway if g.event_type == "refund"]
    _need(len(refunds) == 1, "no single gateway refund among the subjects")
    gateway = refunds[0]
    _need(gateway.gross_minor < 0, "a refund's gross is a debit")
    rows = ev.ledger
    _need(
        len(rows) <= 1 and len(ev.subjects) == 1 + len(rows),
        "the break holds more than a refund and its ledger row",
    )
    for row in rows:
        _need(
            row.event_type == "refund"
            and row.currency == gateway.settle_currency
            and _same(row.amount_minor, gateway.gross_minor, rules),
            "the ledger row is not the same refund",
        )
    _need(gateway.order_ref is not None, "the refund names no order")
    captures = [r for r in ev.related if isinstance(r, GatewayRecord) and r.event_type == "capture"]
    _need(len(captures) == 1, f"{len(captures)} gateway captures on the order, need exactly one")
    original = captures[0]
    refunded = net_of(0, gateway.gross_minor)
    _need(refunded < original.gross_minor, "the refund is not less than the capture")
    parts = (
        Part("original_capture", original.natural_key),
        Part("original_capture_minor", original.gross_minor),
        Part("refunded_part_minor", refunded),
        Part("remaining_minor", net_of(original.gross_minor, refunded)),
    )
    return Hit(Certainty.REFUND_PARTIAL, gateway.gross_minor, gateway.settle_currency, parts)


def _fee_tax(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """The residual equals the tax rate applied to the computed fee, never to the gross."""
    _, gateway = _capture_pair(ev, rules)
    expected = _expected(gateway, rules)
    unreported = _unreported(gateway)
    missing = net_of(expected.tax, gateway.tax_minor)
    _need(_same(gateway.fee_minor, expected.fee, rules), "the reported fee is not the rule's fee")
    _need(
        missing != 0 and _same(unreported, missing, rules),
        "the unreported amount is not the tax the line leaves out",
    )
    parts = (
        Part("reported_fee_minor", gateway.fee_minor),
        Part("reported_tax_minor", gateway.tax_minor),
        Part("expected_tax_minor", expected.tax),
        Part("tax_bps_used", expected.tax_bps_used),
        Part("unreported_minor", unreported),
    )
    return Hit(Certainty.ARITHMETIC, net_of(0, unreported), gateway.settle_currency, parts)


def _fee(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """Gateway net equals ledger gross less the fee on that gross."""
    _, gateway = _capture_pair(ev, rules)
    expected = _expected(gateway, rules)
    unreported = _unreported(gateway)
    _need(
        unreported != 0 and _same(unreported, expected.fee, rules),
        "the amount withheld without being reported is not the rule's fee",
    )
    _need(
        _same(gateway.net_minor, net_of(gateway.gross_minor, expected.fee), rules),
        "the net is not the gross less the fee",
    )
    parts = (
        Part("expected_fee_minor", expected.fee),
        Part("fee_bps_used", expected.fee_bps_used),
        Part("reported_fee_minor", gateway.fee_minor),
        Part("unreported_minor", unreported),
    )
    return Hit(Certainty.ARITHMETIC, net_of(0, unreported), gateway.settle_currency, parts)


def _timing_cutoff(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """Captured after the daily cutoff: amount exact, settlement one cycle later."""
    _need(len(ev.subjects) == 1 and len(ev.gateway) == 1, "not a lone gateway line")
    line = ev.gateway[0]
    settlement = rules.settlement
    _need(line.event_type == "capture", "not a capture")
    _need(line.payout_ref is None, "the line already names a payout")
    local = to_local(line.captured_at, settlement.timezone)
    _need(is_after_cutoff(local, settlement.cutoff_local), "captured before the cutoff")
    _need(
        any(g.leg is Leg.LEDGER_GATEWAY and g.residual_minor == 0 for g in ev.matched),
        "no ledger row agrees with the capture exactly",
    )
    parts = (
        Part("pending_settlement_minor", line.net_minor),
        Part("cutoff_local", settlement.cutoff_local.isoformat()),
        Part("settles_on", format_date(credit_date(line.captured_at, rules))),
    )
    return Hit(Certainty.TIMING_CUTOFF, 0, line.settle_currency, parts)


def _timing_bank(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """A payout with a UTR and no bank line within the lag window."""
    _need(len(ev.subjects) == 1 and len(ev.payouts) == 1, "not a lone payout")
    payout = ev.payouts[0]
    _need(Leg.PAYOUT_BANK in ev.legs, "the payout is matched to a bank line")
    _need(bool(payout.payout_ref), "the payout carries no UTR")
    due = payout_day(payout, rules)
    deadline = credit_deadline(due, rules)
    _need(
        ev.statement_end is None or ev.statement_end <= deadline,
        "the statement runs past the lag window and still shows no credit",
    )
    parts = (
        Part("payout_net_minor", payout.net_minor),
        Part("utr", payout.payout_ref),
        Part("window_start", format_date(due)),
        Part("window_end", format_date(deadline)),
    )
    return Hit(Certainty.TIMING_BANK, net_of(0, payout.net_minor), payout.currency, parts)


def _bank_charge(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """A small debit on the bank side with no gateway counterpart."""
    _need(len(ev.subjects) == 1 and len(ev.bank) == 1, "not a lone bank line")
    line = ev.bank[0]
    limit = rules.bank_charge.max_abs_minor
    _need(line.utr is None, "the line carries a UTR, so it names a payout")
    _need(line.amount_minor < 0, "the line is a credit")
    _need(within(line.amount_minor, 0, limit), "the debit is larger than a bank charge")
    parts = (Part("bank_debit_minor", line.amount_minor), Part("limit_minor", limit))
    return Hit(Certainty.BANK_CHARGE, line.amount_minor, line.currency, parts)


def _rounding(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """The residual is within the per-row rounding the rules absorb."""
    absorb = rules.tolerances.rounding_absorb_minor
    parts: tuple[Part, ...]
    if len(ev.partial_groups) == 1:  # matched, but with a residual left over
        residual = ev.partial_groups[0].residual_minor
        _need(within(residual, 0, absorb), "the residual is beyond the absorb limit")
        parts = (Part("residual_minor", residual), Part("absorb_limit_minor", absorb))
        return Hit(Certainty.ROUNDING, net_of(0, residual), ev.currency, parts)
    _, gateway = _capture_pair(ev, rules)
    expected = _expected(gateway, rules)
    difference = net_of(gateway.net_minor, expected.net)
    _need(difference != 0, "the line agrees with the rules to the minor unit")
    _need(within(difference, 0, absorb), "the difference is beyond the absorb limit")
    parts = (
        Part("reported_net_minor", gateway.net_minor),
        Part("expected_net_minor", expected.net),
        Part("difference_minor", difference),
        Part("absorb_limit_minor", absorb),
    )
    return Hit(Certainty.ROUNDING, difference, gateway.settle_currency, parts)


def _unidentified(ev: BreakEvidence, rules: RuleSet) -> Hit:
    """An unmatched bank line after all stages."""
    _need(len(ev.subjects) == 1 and len(ev.bank) == 1, "not a lone bank line")
    line = ev.bank[0]
    parts = (Part("bank_amount_minor", line.amount_minor), Part("utr", line.utr or "none"))
    return Hit(Certainty.UNIDENTIFIED, line.amount_minor, line.currency, parts)


type Signature = Callable[[BreakEvidence, RuleSet], Hit]

# Most specific first. A general test goes after every precise one it could swallow:
# ROUNDING, a small residual, would claim a fee or a tax line if it came earlier, and
# UNIDENTIFIED, any bank line, is the catch-all of its side.
SIGNATURES: tuple[tuple[Cause, Signature], ...] = (
    (Cause.DUPLICATE, _duplicate),
    (Cause.CHARGEBACK, _chargeback),
    (Cause.FX_RATE, _fx_rate),
    (Cause.REFUND_PARTIAL, _refund_partial),
    (Cause.FEE_TAX, _fee_tax),
    (Cause.FEE, _fee),
    (Cause.TIMING_CUTOFF, _timing_cutoff),
    (Cause.TIMING_BANK, _timing_bank),
    (Cause.BANK_CHARGE, _bank_charge),
    (Cause.ROUNDING, _rounding),
    (Cause.UNIDENTIFIED, _unidentified),
)


# --- the amount of a break nothing explains --------------------------------------------------


def observed_amount(ev: BreakEvidence) -> int:
    """The amount to carry for an unexplained break, in ``ev.currency``, signed.

    A residual a group still carries, or the one a payout's members leave; failing
    that, the gateway's net less the ledger's where both are present; failing that,
    what the records themselves hold.
    """
    if ev.partial_groups:
        return net_of(0, ev.partial_groups[0].residual_minor)
    for finding in ev.findings:
        residual = finding.detail.get("residual_minor")
        if finding.kind is EvidenceKind.GROUPING_RESIDUAL and isinstance(residual, int):
            return net_of(0, residual)
    currency = ev.currency
    ledger = [r.amount_minor for r in ev.ledger if r.currency == currency]
    gateway = [r.net_minor for r in ev.gateway if r.settle_currency == currency]
    payouts = [r.net_minor for r in ev.payouts if r.currency == currency]
    bank = [r.amount_minor for r in ev.bank if r.currency == currency]
    if ledger and gateway:
        return net_of(total(*gateway), *ledger)
    return total(*(gateway or payouts or bank or ledger))


def classify(evidence: BreakEvidence, rules: RuleSet) -> Classification:
    """The first signature that holds, or UNCLASSIFIED, with every one that failed before it."""
    tried: list[Attempt] = []
    for cause, signature in SIGNATURES:
        try:
            hit = signature(evidence, rules)
        except SignatureError as no:
            tried.append(Attempt(cause, str(no)))
            continue
        return Classification(
            cause,
            hit.confidence_permille,
            hit.amount_minor,
            hit.currency,
            hit.parts,
            tuple(tried),
        )
    return Classification(
        Cause.UNCLASSIFIED,
        Certainty.UNCLASSIFIED,
        observed_amount(evidence),
        evidence.currency,
        (),
        tuple(tried),
    )


def classification_payload(classification: Classification) -> dict[str, object]:
    """The classification as plain JSON."""
    return {
        "cause": classification.cause.value,
        "confidence_permille": classification.confidence_permille,
        "amount_minor": classification.amount_minor,
        "currency": classification.currency,
        "decomposition": [{"name": p.name, "value": p.value} for p in classification.decomposition],
        "tried": [{"cause": a.cause.value, "reason": a.reason} for a in classification.tried],
    }
