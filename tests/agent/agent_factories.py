"""Model inputs and responses for the agent tests. Plain values: no database, no network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from recon.agent.config import Policy, load_policy
from recon.agent.payload import ModelInput, RecordView, model_input, record_view

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
POLICY: Policy = load_policy(CONFIG / "policy.yaml")
FIXTURES = REPO / "tests" / "fixtures" / "agent_cache"

LEDGER_A = "ledger:internal:le_20261205_0000388"
LEDGER_B = "ledger:internal:le_20261205_0003317"
GW_A = "gw:razorpay:pay_4786zf1r42nvm3"
GW_B = "gw:razorpay:pay_7fe6ipb37210ov"
GROUP = "69fdc956f706b97aa0b995f1042af8da4f255021833094a6c86aaaeb02899d9c"


def ledger(ref: str, amount: str, **extra: str) -> RecordView:
    entry = ref.rsplit(":", 1)[1]
    fields = {"entry_id": entry, "amount": amount, "currency": "INR", "event_type": "capture"}
    return record_view(ref, "ledger", {**fields, **extra})


def gateway(ref: str, gross: str, net: str) -> RecordView:
    payment = ref.rsplit(":", 1)[1]
    fields = {"payment_id": payment, "gross": gross, "fee": "22.69", "tax": "4.08", "net": net}
    return record_view(ref, "gateway_txn", fields)


def ambiguous_break(**ledger_extra: str) -> ModelInput:
    """Two ledger rows and two gateway lines the tolerance stage could not choose between."""
    evidence = {
        "subjects": [GW_A, GW_B, LEDGER_A, LEDGER_B],
        "legs": ["ledger_gateway"],
        "findings": [
            {
                "leg": "ledger_gateway",
                "stage": "tolerance",
                "kind": "ambiguous_candidates",
                "subjects": [subject],
                "detail": {"candidate_count": 2},
            }
            for subject in (LEDGER_A, LEDGER_B)
        ],
        "rejections": [
            {"subject": s, "candidate": c, "stage": "tolerance", "reason": "ambiguous_candidates"}
            for s in (LEDGER_A, LEDGER_B)
            for c in (GW_A, GW_B)
        ],
        "deltas": [],
        "matched_groups": [GROUP],
        "related": [],
        "statement_end": "2026-12-08",
        "rule_values": {
            "rule_set_id": "razorpay-domestic",
            "rule_version": "2026.12.02",
            "config_hash": "bb8d89ce0d5597dc6d05db283195ed4d6c379c7cb1b03cbb071e389777fe9785",
            "values": {"tolerances.amount_date.amount_minor": 100},
        },
    }
    classification = {
        "cause": "UNCLASSIFIED",
        "tried": [{"cause": "DUPLICATE", "reason": "no one payment id is shared by ledger rows"}],
    }
    return model_input(
        break_ref="break:" + "ab" * 32,
        amount_minor=-113437,
        currency="INR",
        minor_unit_scale=100,
        evidence=evidence,
        classification=classification,
        records=[
            ledger(LEDGER_A, "1134.37", **ledger_extra),
            ledger(LEDGER_B, "1134.37"),
            gateway(GW_A, "1134.37", "1107.60"),
            gateway(GW_B, "1134.37", "1107.60"),
        ],
    )


def response(**overrides: object) -> str:
    """A response that passes every check against ``ambiguous_break()``, as raw JSON text."""
    body: dict[str, Any] = {
        "cause": "UNCLASSIFIED",
        "confidence_permille": 400,
        "explanation": (
            "Two ledger rows of 1,134.37 each and two gateway captures of 1134.37 agree on "
            "amount, and the tolerance stage found two candidates for each row, so it could "
            "not choose a pairing."
        ),
        "proposed_action": "manual_match",
        "action_params": {
            "pairs": [
                {"ledger_ref": LEDGER_A, "gateway_ref": GW_A},
                {"ledger_ref": LEDGER_B, "gateway_ref": GW_B},
            ]
        },
        "evidence_refs": [LEDGER_A, LEDGER_B, GW_A, GW_B],
        "uncertain_about": "which capture belongs to which order",
    }
    body.update(overrides)
    return json.dumps(body)
