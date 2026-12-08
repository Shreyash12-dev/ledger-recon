"""Match group identity: a fingerprint over the rule version, the stage and the allocations.

Identical inputs and rules give an identical fingerprint, whatever order the
members were found in, which is what makes two runs comparable. The serialised
form is written out here, field by field, so no library default can change it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from recon.engine.model import Member, Stage


def group_fingerprint(
    rule_set_id: str, rule_version: str, stage: Stage, members: Iterable[Member]
) -> str:
    """SHA-256 over ``[rule_set_id, rule_version, stage, sorted members]``.

    Each member is ``[natural_key, role, allocated_minor]``: the record type is
    already the natural key's prefix. JSON arrays keep the fields apart, so no two
    different member lists can serialise to the same text.
    """
    rows = sorted([m.natural_key, m.role.value, m.allocated_minor] for m in members)
    document = [rule_set_id, rule_version, stage.value, rows]
    text = json.dumps(document, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()
