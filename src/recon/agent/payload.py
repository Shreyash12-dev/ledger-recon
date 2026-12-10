"""What the model is shown about one break, and what that lets it cite.

A ``ModelInput`` is the break as the engine left it (amount, currency, its
evidence and the classifier's failed attempts) plus every field of every record
the evidence names, exactly as the source file wrote it. It is the whole of what
the model sees, so it is also the whole of what the validator lets the model
cite: every number in an explanation must occur in it, and every reference must
be one of its record keys or group fingerprints.

Record fields are strings from the source. Some of them, a narration or a
description, are written by whoever sent the money and must be treated as
hostile; the prompt fences them off as data (``recon.agent.prompts``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from recon.audit.chain import canonical_json, digest, to_json_value


@dataclass(frozen=True)
class RecordView:
    """One source record, by natural key, with every field the source gave it."""

    ref: str
    source_type: str
    fields: tuple[tuple[str, str], ...]  # by field name


@dataclass(frozen=True)
class ModelInput:
    break_ref: str  # "break:<fingerprint>"
    amount_minor: int
    currency: str
    minor_unit_scale: int
    evidence: Mapping[str, Any]  # recon.breaks.evidence.evidence_payload
    classification: Mapping[str, Any]  # recon.breaks.classify.classification_payload
    records: tuple[RecordView, ...]  # by ref

    def payload(self) -> dict[str, Any]:
        """The input as plain JSON: what is hashed for the cache and grounded against."""
        return {
            "break": {
                "ref": self.break_ref,
                "amount_minor": self.amount_minor,
                "currency": self.currency,
                "minor_unit_scale": self.minor_unit_scale,
            },
            "evidence": dict(self.evidence),
            "classifier": {"tried": list(self.classification.get("tried", []))},
            "records": [
                {"ref": r.ref, "source_type": r.source_type, "fields": dict(r.fields)}
                for r in self.records
            ],
        }

    def canonical(self) -> str:
        """The payload as canonical JSON: sorted keys, no spaces, integers only."""
        return canonical_json(to_json_value(self.payload()))

    def digest(self) -> str:
        return digest(self.payload())

    @property
    def refs(self) -> frozenset[str]:
        """Every id the model may cite: the records shown, and the groups the evidence names."""
        groups = self.evidence.get("matched_groups", [])
        return frozenset(
            [self.break_ref, *(r.ref for r in self.records), *(str(g) for g in groups)]
        )


def referenced_keys(evidence: Mapping[str, Any]) -> tuple[str, ...]:
    """The natural keys an evidence payload names: subjects, rejected candidates, related."""
    keys: set[str] = set(evidence.get("subjects", []))
    keys.update(str(r["candidate"]) for r in evidence.get("rejections", []))
    keys.update(evidence.get("related", []))
    return tuple(sorted(keys))


def record_view(ref: str, source_type: str, raw: Mapping[str, object]) -> RecordView:
    """A record's source fields as strings. Bookkeeping keys (``_source_tz``) are left out."""
    fields = sorted(
        (str(name), "" if value is None else str(value))
        for name, value in raw.items()
        if not str(name).startswith("_")
    )
    return RecordView(ref, source_type, tuple(fields))


def model_input(  # noqa: PLR0913 -- the break's own facts, as stored
    *,
    break_ref: str,
    amount_minor: int,
    currency: str,
    minor_unit_scale: int,
    evidence: Mapping[str, Any],
    classification: Mapping[str, Any],
    records: Sequence[RecordView],
) -> ModelInput:
    return ModelInput(
        break_ref=break_ref,
        amount_minor=amount_minor,
        currency=currency,
        minor_unit_scale=minor_unit_scale,
        evidence=evidence,
        classification=classification,
        records=tuple(sorted(records, key=lambda r: r.ref)),
    )
