"""Canonical JSON, over generated values.

The serialiser is written by hand so that no library default can change a
stored hash. These properties check it against the standard library's strict
settings today, so that a divergence in either one shows up here.
"""

from __future__ import annotations

import json

from hypothesis import given
from hypothesis import strategies as st

from recon.audit.chain import JsonValue, canonical_json

# Postgres jsonb refuses U+0000, and the chain refuses it with it.
text = st.text(alphabet=st.characters(blacklist_characters="\x00"))
json_values: st.SearchStrategy[JsonValue] = st.recursive(
    st.none() | st.booleans() | st.integers() | text,
    lambda children: st.lists(children) | st.dictionaries(text, children),
    max_leaves=30,
)


@given(json_values)
def test_matches_the_standard_library_in_its_strictest_form(value: JsonValue) -> None:
    expected = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    assert canonical_json(value) == expected


@given(json_values)
def test_parses_back_to_the_same_value(value: JsonValue) -> None:
    assert json.loads(canonical_json(value)) == value


@given(json_values)
def test_is_a_fixed_point(value: JsonValue) -> None:
    once = canonical_json(value)
    assert canonical_json(json.loads(once)) == once


@given(st.dictionaries(text, st.integers(), min_size=2))
def test_does_not_depend_on_key_insertion_order(value: dict[str, int]) -> None:
    reversed_order = dict(reversed(list(value.items())))
    assert canonical_json(value) == canonical_json(reversed_order)


@given(json_values)
def test_is_plain_ascii(value: JsonValue) -> None:
    assert canonical_json(value).isascii()
