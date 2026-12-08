"""Group fingerprints: same rules, stage and allocations give the same id, in any order."""

import re

from recon.engine.fingerprint import group_fingerprint
from recon.engine.model import Member, RecordType, Role, Stage

MEMBERS = (
    Member(RecordType.LEDGER, "ledger:internal:le_1", Role.PRINCIPAL, 100_000),
    Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.PRINCIPAL, 100_000),
    Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.FEE, 2_000),
    Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.TAX, 360),
)


def fingerprint(
    members: tuple[Member, ...] = MEMBERS,
    *,
    rule_set: str = "razorpay-domestic",
    version: str = "2026.12.01",
    stage: Stage = Stage.EXACT,
) -> str:
    return group_fingerprint(rule_set, version, stage, members)


def test_is_a_sha256_hex_digest() -> None:
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint())


def test_member_order_does_not_matter() -> None:
    assert fingerprint(MEMBERS[::-1]) == fingerprint()
    assert fingerprint((MEMBERS[2], MEMBERS[0], MEMBERS[3], MEMBERS[1])) == fingerprint()


def test_rule_version_is_part_of_it() -> None:
    assert fingerprint(version="2026.12.02") != fingerprint()


def test_rule_set_is_part_of_it() -> None:
    assert fingerprint(rule_set="other-gateway") != fingerprint()


def test_stage_is_part_of_it() -> None:
    assert fingerprint(stage=Stage.TOLERANCE) != fingerprint()


def test_allocated_amounts_are_part_of_it() -> None:
    changed = (*MEMBERS[:3], Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.TAX, 361))
    assert fingerprint(changed) != fingerprint()


def test_roles_are_part_of_it() -> None:
    swapped = (
        *MEMBERS[:2],
        Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.TAX, 2_000),
        Member(RecordType.GATEWAY_TXN, "gw:razorpay:pay_1", Role.FEE, 360),
    )
    assert fingerprint(swapped) != fingerprint()


def test_natural_keys_are_part_of_it() -> None:
    other = (Member(RecordType.LEDGER, "ledger:internal:le_2", Role.PRINCIPAL, 100_000),)
    assert fingerprint((*other, *MEMBERS[1:])) != fingerprint()


def test_fields_cannot_run_together() -> None:
    # A naive concatenation would make these two member lists hash alike.
    a = (Member(RecordType.LEDGER, "ledger:internal:le_1", Role.PRINCIPAL, 12),)
    b = (Member(RecordType.LEDGER, "ledger:internal:le_11", Role.PRINCIPAL, 2),)
    assert fingerprint(a) != fingerprint(b)
