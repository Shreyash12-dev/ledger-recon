"""Break identity: a fingerprint over the cause and the subject records, and not the amount.

A break's amount can move as more evidence arrives; its subjects cannot. With the
amount in the fingerprint, every new piece of evidence would open a second break
for the same underlying problem. The serialisation is written out here, field by
field, so no library default can change a stored identity.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable


def break_fingerprint(cause: str, subjects: Iterable[str]) -> str:
    """SHA-256 over the compact JSON of ``["break", cause, sorted subject natural keys]``.

    JSON arrays keep the subjects apart, so ``["ab", "c"]`` and ``["a", "bc"]``
    are different breaks.
    """
    document = ["break", cause, sorted(subjects)]
    text = json.dumps(document, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()
