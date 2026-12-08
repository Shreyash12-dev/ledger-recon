"""Load, check, hash and publish rule sets, and pick the fee rule for a transaction."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from itertools import combinations
from pathlib import Path
from typing import Protocol

import yaml
from pydantic import ValidationError

from recon.rules.schema import AppliesTo, FeeRule, RuleFile, RuleSet


class RuleError(ValueError):
    """A rule set that cannot be used; the message names the offending key."""


class RuleSetModifiedError(RuleError):
    """A published version whose content has changed."""

    def __init__(self, rule_set_id: str, version: str, stored: str, computed: str) -> None:
        super().__init__(
            f"rule set {rule_set_id}@{version} was modified after it was published: "
            f"stored hash {stored}, computed hash {computed}. "
            "Publish a new version instead of editing this one."
        )
        self.stored_hash = stored
        self.computed_hash = computed


class NoFeeRuleError(RuleError):
    """No fee rule covers a transaction."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated key instead of keeping the last one."""


def _construct_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[object, object]:
    seen: set[str] = set()
    for key_node, _ in node.value:
        if isinstance(key_node, yaml.ScalarNode):
            if key_node.value in seen:
                line = key_node.start_mark.line + 1
                raise RuleError(f"duplicate key {key_node.value!r} on line {line}")
            seen.add(key_node.value)
    return loader.construct_mapping(node)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _read_yaml(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
        return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 -- a SafeLoader subclass
    except (OSError, yaml.YAMLError, RuleError) as exc:
        raise RuleError(f"{path}: {exc}") from exc


def _key_path(location: tuple[int | str, ...]) -> str:
    """("fees", 0, "tax", "base") -> "fees[0].tax.base"."""
    path = ""
    for part in location:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    return path.removeprefix(".") or "(top level)"


def _read_holidays(path: Path) -> tuple[date, ...]:
    document = _read_yaml(path)
    listed = document.get("holidays") if isinstance(document, dict) else None
    if not isinstance(listed, list) or not all(
        isinstance(day, date) and not isinstance(day, datetime) for day in listed
    ):
        raise RuleError(f"{path}: holidays: expected a list of unquoted YYYY-MM-DD dates")
    return tuple(sorted(set(listed)))


def load_rule_set(path: Path, config_dir: Path) -> RuleSet:
    """Read and validate a rule file. ``holidays_ref`` is relative to ``config_dir``."""
    try:
        written = RuleFile.model_validate(_read_yaml(path))
    except ValidationError as exc:
        problems = "; ".join(f"{_key_path(e['loc'])}: {e['msg']}" for e in exc.errors())
        raise RuleError(f"{path}: {problems}") from exc
    _refuse_ambiguous_fees(written, path)
    holidays = _read_holidays(config_dir / written.settlement.holidays_ref)
    return RuleSet(**dict(written), holidays=holidays)


# --- fee rule resolution ------------------------------------------------------


def _specificity(applies_to: AppliesTo) -> int:
    return sum(value is not None for value in (applies_to.instrument, applies_to.scope))


def _could_both_match(first: AppliesTo, second: AppliesTo) -> bool:
    return all(
        a is None or b is None or bool(set(a) & set(b))
        for a, b in ((first.instrument, second.instrument), (first.scope, second.scope))
    )


def _refuse_ambiguous_fees(rules: RuleFile, path: Path) -> None:
    for (i, first), (j, second) in combinations(enumerate(rules.fees), 2):
        if _specificity(first.applies_to) == _specificity(second.applies_to) and _could_both_match(
            first.applies_to, second.applies_to
        ):
            raise RuleError(
                f"{path}: fees[{i}] and fees[{j}] are equally specific and can match the "
                "same transaction; there is no precedence by file order"
            )


def _matches(applies_to: AppliesTo, instrument: str | None, scope: str | None) -> bool:
    return (applies_to.instrument is None or instrument in applies_to.instrument) and (
        applies_to.scope is None or scope in applies_to.scope
    )


def resolve_fee_rule(rules: RuleSet, instrument: str | None, scope: str | None) -> FeeRule:
    """The most specific fee rule covering this transaction.

    ``load_rule_set`` has already refused files where two could tie.
    """
    matching = [rule for rule in rules.fees if _matches(rule.applies_to, instrument, scope)]
    if not matching:
        raise NoFeeRuleError(f"no fee rule covers instrument={instrument!r} scope={scope!r}")
    return max(matching, key=lambda rule: _specificity(rule.applies_to))


# --- identity -----------------------------------------------------------------


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def resolved_form(rules: RuleSet) -> dict[str, object]:
    """The rule set as plain data, with order-free lists in a fixed order."""
    # exclude_none: a new optional key must not change the hash of old versions.
    data = rules.model_dump(mode="json", exclude_none=True)
    data["fees"].sort(key=_canonical_json)
    data["policy"]["auto_resolve"].sort(key=_canonical_json)
    data["policy"]["require_approval"]["causes"].sort()
    return data


def config_hash(rules: RuleSet) -> str:
    """SHA-256 over the resolved rule set: unmoved by comments, layout or ordering."""
    return hashlib.sha256(_canonical_json(resolved_form(rules)).encode("utf-8")).hexdigest()


class RuleSetStore(Protocol):
    """Where published versions are remembered (Postgres, outside the core)."""

    def insert_if_absent(
        self, rule_set_id: str, version: str, config_hash: str, resolved: Mapping[str, object]
    ) -> str:
        """Store this version unless it exists, and return the hash stored for it."""
        ...


def publish(rules: RuleSet, store: RuleSetStore) -> str:
    """Record a version on first use and refuse it if its content has since changed."""
    header = rules.rule_set
    computed = config_hash(rules)
    stored = store.insert_if_absent(header.id, header.version, computed, resolved_form(rules))
    if stored != computed:
        raise RuleSetModifiedError(header.id, header.version, stored, computed)
    return computed
