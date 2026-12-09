"""Break detection: evidence, classification, identity and severity, as one pure function.

``detect_breaks`` takes what the cascade produced and the rules it ran under and
returns every break, in natural-key order. It is deterministic: the same records
and rule version give the same breaks, whatever order the records arrived in.
Storing them is ``recon.run.breaks``; nothing here touches a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from recon.breaks.classify import Classification, classify
from recon.breaks.evidence import BreakEvidence, build_break_evidence
from recon.breaks.fingerprint import break_fingerprint
from recon.engine.cascade import CascadeResult
from recon.engine.records import Records
from recon.rules.schema import Cause, RuleSet


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class Break:
    fingerprint: str
    cause: Cause
    severity: Severity
    amount_minor: int  # signed; see ``Classification`` for what it is the difference of
    currency: str
    subjects: tuple[str, ...]  # natural keys, sorted
    rule_version: str
    evidence: BreakEvidence
    classification: Classification


def severity_for(cause: Cause, rules: RuleSet) -> Severity:
    """Severity from the policy section: what may be absorbed is low, what needs a human is high.

    A cause the policy lists in neither place is medium. Nothing about severity
    is decided in code, so changing the policy changes it.
    """
    policy = rules.policy
    if any(rule.cause is cause for rule in policy.auto_resolve):
        return Severity.LOW
    if cause in policy.require_approval.causes:
        return Severity.HIGH
    return Severity.MEDIUM


def detect_breaks(records: Records, result: CascadeResult, rules: RuleSet) -> tuple[Break, ...]:
    """Every break left after the last stage, classified, in natural-key order."""
    found: list[Break] = []
    for evidence in build_break_evidence(records, result, rules):
        classification = classify(evidence, rules)
        found.append(
            Break(
                fingerprint=break_fingerprint(classification.cause.value, evidence.keys),
                cause=classification.cause,
                severity=severity_for(classification.cause, rules),
                amount_minor=classification.amount_minor,
                currency=classification.currency,
                subjects=evidence.keys,
                rule_version=rules.rule_set.version,
                evidence=evidence,
                classification=classification,
            )
        )
    return tuple(found)
