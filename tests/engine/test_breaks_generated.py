"""Break detection on generated days, checked against the generator's ground truth.

``labels.json`` names every injected anomaly: its cause, the records that make it
up and the delta it should leave. A break answers a label when it shares a
subject record with it. Three things are asserted:

* nearly every labelled anomaly is found, with its labelled cause;
* no break carries a *specific* cause the labels contradict (UNCLASSIFIED is a
  valid answer to anything, and the only one allowed for a break nothing
  labels, such as a pair whose reference was damaged and whose amount is shared);
* where the cause is right, so is the amount.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

import pytest
from engine_factories import RULES
from generated_days import GeneratedDay, generate

from recon.breaks.detect import Break, detect_breaks
from recon.engine.cascade import CascadeResult, run_cascade
from recon.engine.records import Records
from recon.rules.schema import Cause


@dataclass(frozen=True)
class Detected:
    day: GeneratedDay
    result: CascadeResult
    breaks: tuple[Break, ...]

    @property
    def anomalies(self) -> list[dict[str, Any]]:
        return list(self.day.labels["anomalies"])


@pytest.fixture(scope="module", params=["normal", "hard"])
def detected(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Detected:
    day = generate(tmp_path_factory.mktemp(request.param), request.param, txns=2_000)
    result = run_cascade(day.records, RULES)
    return Detected(day, result, detect_breaks(day.records, result, RULES))


def answering(found: Detected, anomaly: dict[str, Any]) -> list[Break]:
    """The breaks that share a subject with this anomaly."""
    subjects = set(anomaly["subjects"])
    return [b for b in found.breaks if subjects & set(b.subjects)]


def labelled_causes(found: Detected, brk: Break) -> set[str]:
    return {a["cause"] for a in found.anomalies if set(a["subjects"]) & set(brk.subjects)}


# --- the exit criteria ---------------------------------------------------------------------


def test_at_least_90_percent_of_labelled_anomalies_are_given_the_labelled_cause(
    detected: Detected,
) -> None:
    anomalies = detected.anomalies
    assert anomalies
    missed = [
        (a["cause"], a["subjects"], [b.cause.value for b in answering(detected, a)])
        for a in anomalies
        if not any(b.cause.value == a["cause"] for b in answering(detected, a))
    ]
    right = len(anomalies) - len(missed)
    assert right * 10 >= len(anomalies) * 9, f"{right}/{len(anomalies)} right; missed {missed}"


def test_no_break_is_ever_given_a_cause_the_labels_contradict(detected: Detected) -> None:
    contradicted = [
        (b.cause.value, b.subjects, sorted(labelled_causes(detected, b)))
        for b in detected.breaks
        if b.cause is not Cause.UNCLASSIFIED and b.cause.value not in labelled_causes(detected, b)
    ]
    assert contradicted == []


def test_where_the_cause_is_right_the_amount_is_the_labelled_delta(detected: Detected) -> None:
    wrong = [
        (a["cause"], a["subjects"], b.amount_minor, a["expected_delta_minor"])
        for a in detected.anomalies
        for b in answering(detected, a)
        if b.cause.value == a["cause"] and b.amount_minor != a["expected_delta_minor"]
    ]
    assert wrong == []


def test_every_cause_the_day_injects_is_found_at_least_once(detected: Detected) -> None:
    injected = {a["cause"] for a in detected.anomalies}
    found = {
        a["cause"]
        for a in detected.anomalies
        if any(b.cause.value == a["cause"] for b in answering(detected, a))
    }
    assert injected == found
    assert len(injected) == len(Cause) - 1  # every taxonomy cause, and not UNCLASSIFIED


# --- coverage and identity --------------------------------------------------------------------


def test_every_unmatched_record_belongs_to_exactly_one_break(detected: Detected) -> None:
    keys = [k for b in detected.breaks for k in b.subjects]
    assert len(keys) == len(set(keys))
    assert detected.result.unmatched <= set(keys)


def test_breaks_come_in_a_total_order_with_distinct_fingerprints(detected: Detected) -> None:
    fingerprints = [b.fingerprint for b in detected.breaks]
    assert len(fingerprints) == len(set(fingerprints))
    assert [b.subjects for b in detected.breaks] == sorted(b.subjects for b in detected.breaks)


def test_every_break_is_a_proper_unit_of_work(detected: Detected) -> None:
    for brk in detected.breaks:
        assert brk.subjects == tuple(sorted(brk.subjects))
        assert len(brk.currency) == 3
        assert brk.rule_version == RULES.rule_set.version
        assert brk.evidence.rule_values.rule_version == brk.rule_version
        if brk.cause is not Cause.UNCLASSIFIED:
            assert brk.classification.decomposition, brk.cause
            assert brk.classification.confidence_permille > 0
        else:
            assert brk.classification.confidence_permille == 0


def test_detection_is_indifferent_to_row_order(detected: Detected) -> None:
    records = detected.day.records
    expected = [(b.fingerprint, b.cause, b.amount_minor) for b in detected.breaks]
    rng = random.Random(11)  # noqa: S311 -- a reproducible shuffle
    for _ in range(3):
        shuffled = Records(
            ledger=tuple(rng.sample(records.ledger, len(records.ledger))),
            gateway=tuple(rng.sample(records.gateway, len(records.gateway))),
            payouts=tuple(rng.sample(records.payouts, len(records.payouts))),
            bank=tuple(rng.sample(records.bank, len(records.bank))),
        )
        result = run_cascade(shuffled, RULES)
        again = detect_breaks(shuffled, result, RULES)
        assert [(b.fingerprint, b.cause, b.amount_minor) for b in again] == expected


def test_running_detection_twice_gives_the_same_breaks(detected: Detected) -> None:
    again = detect_breaks(detected.day.records, run_cascade(detected.day.records, RULES), RULES)
    assert [b.fingerprint for b in again] == [b.fingerprint for b in detected.breaks]
