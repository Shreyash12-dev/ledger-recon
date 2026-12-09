"""Rule file validation, fee rule resolution, the config hash and publishing."""

import re
import shutil
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from recon.rules.loader import (
    NoFeeRuleError,
    RuleError,
    RuleSetModifiedError,
    config_hash,
    load_rule_set,
    publish,
    resolve_fee_rule,
)
from recon.rules.schema import RuleSet, Tax, TaxBase

CONFIG = Path(__file__).resolve().parents[2] / "config"
Edit = Callable[[dict[str, Any]], object]


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    shutil.copytree(CONFIG, tmp_path / "config")
    return tmp_path / "config"


def rule_path(config_dir: Path) -> Path:
    return config_dir / "gateways" / "razorpay.yaml"


def load(config_dir: Path) -> RuleSet:
    return load_rule_set(rule_path(config_dir), config_dir)


def edit(config_dir: Path, change: Edit) -> None:
    """Rewrite the rule file with ``change`` applied. This also drops its comments."""
    document = yaml.safe_load(rule_path(config_dir).read_text(encoding="utf-8"))
    change(document)
    rule_path(config_dir).write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def replace_text(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


# --- loading and validation ----------------------------------------------------


def test_the_committed_rule_set_loads(config_dir: Path) -> None:
    rules = load(config_dir)
    assert (rules.rule_set.id, rules.rule_set.version) == ("razorpay-domestic", "2026.12.02")
    assert rules.fees[0].tax.base is TaxBase.FEE
    assert date(2026, 1, 26) in rules.holidays


def test_tax_base_has_no_default() -> None:
    assert Tax.model_fields["base"].is_required()


def _set(document: dict[str, Any], path: str, value: object) -> None:
    *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
    node: Any = document
    for part in parents:
        node = node[part]
    node[last] = value


def _drop(document: dict[str, Any], path: str) -> None:
    *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
    node: Any = document
    for part in parents:
        node = node[part]
    del node[last]


@pytest.mark.parametrize(
    ("change", "key_path"),
    [
        (lambda d: _drop(d, "fees.0.tax.base"), "fees[0].tax.base"),
        (lambda d: _set(d, "fees.0.tax.base", "net"), "fees[0].tax.base"),
        (lambda d: _drop(d, "chargeback.tax.base"), "chargeback.tax.base"),
        (lambda d: _drop(d, "bank_charge.max_abs_minor"), "bank_charge.max_abs_minor"),
        (lambda d: _set(d, "bank_charge.max_abs_minor", 0), "bank_charge.max_abs_minor"),
        (lambda d: _drop(d, "fx.rounding"), "fx.rounding"),
        (lambda d: _set(d, "fx.rounding", "nearest"), "fx.rounding"),
        (lambda d: _set(d, "fees.1.rate_bps", 3.5), "fees[1].rate_bps"),
        (lambda d: _set(d, "fees.1.rate_bps", "350"), "fees[1].rate_bps"),
        (lambda d: _set(d, "fees.1.rate_bps", True), "fees[1].rate_bps"),
        (lambda d: _set(d, "fees.1.rate_bps", -1), "fees[1].rate_bps"),
        (lambda d: _drop(d, "fees.0.fixed_minor"), "fees[0].fixed_minor"),
        (lambda d: _set(d, "fees.0.rounding.applied_at", "per_day"), "rounding.applied_at"),
        (lambda d: _set(d, "fees.0.rounding.unit_minor", 0), "rounding.unit_minor"),
        (lambda d: _set(d, "fees.0.applies_to.scope", None), "fees[0].applies_to.scope"),
        (lambda d: _set(d, "fees.0.applies_to.instrument", []), "applies_to.instrument"),
        (lambda d: _set(d, "fees.0.applies_to.colour", "red"), "applies_to.colour"),
        (lambda d: _set(d, "fees", []), "fees"),
        (lambda d: _drop(d, "settlement.lag_days"), "settlement.lag_days"),
        (lambda d: _set(d, "settlement.cutoff_local", 1380), "settlement.cutoff_local"),
        (lambda d: _set(d, "settlement.timezone", "Mars/Base"), "settlement.timezone"),
        (lambda d: _set(d, "tolerances.amount_date.amount_bpps", 5), "amount_date.amount_bpps"),
        (lambda d: _set(d, "rule_set.minor_unit_scale", 50), "rule_set.minor_unit_scale"),
        (lambda d: _set(d, "rule_set.version", 2026), "rule_set.version"),
        (lambda d: _set(d, "policy.require_approval.causes", ["CHARGEBAK"]), "causes[0]"),
        (lambda d: _set(d, "policy.auto_resolve.0.requires", "x"), "auto_resolve[0]"),
        (lambda d: _set(d, "policy.require_approval.causes", ["ROUNDING"]), "policy"),
    ],
)
def test_a_bad_file_fails_naming_the_key(config_dir: Path, change: Edit, key_path: str) -> None:
    edit(config_dir, change)
    with pytest.raises(RuleError, match=re.escape(key_path)):
        load(config_dir)


def test_an_unquoted_cutoff_is_refused_not_misread(config_dir: Path) -> None:
    # YAML 1.1 reads 23:00 as the integer 1380.
    replace_text(rule_path(config_dir), '"23:00"', "23:00")
    with pytest.raises(RuleError, match=r"settlement.cutoff_local"):
        load(config_dir)


def test_a_repeated_key_is_refused(config_dir: Path) -> None:
    replace_text(rule_path(config_dir), "rate_bps: 200", "rate_bps: 200\n    rate_bps: 999")
    with pytest.raises(RuleError, match="duplicate key 'rate_bps'"):
        load(config_dir)


@pytest.mark.parametrize("content", ['holidays: ["2026-01-26"]', "holidays: 5", "other: []"])
def test_a_bad_holiday_file_is_refused(config_dir: Path, content: str) -> None:
    (config_dir / "holidays" / "in-2026.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(RuleError, match="holidays"):
        load(config_dir)


def test_a_missing_holiday_file_is_refused(config_dir: Path) -> None:
    (config_dir / "holidays" / "in-2026.yaml").unlink()
    with pytest.raises(RuleError, match="in-2026"):
        load(config_dir)


# --- fee rule resolution -------------------------------------------------------


def fee_rule(applies_to: dict[str, Any], rate_bps: int) -> dict[str, Any]:
    return {
        "applies_to": applies_to,
        "rate_bps": rate_bps,
        "fixed_minor": 0,
        "tax": {"rate_bps": 1800, "base": "fee"},
        "rounding": {"mode": "half_up", "unit_minor": 1, "applied_at": "per_transaction"},
    }


def test_the_committed_rules_resolve(config_dir: Path) -> None:
    rules = load(config_dir)
    assert resolve_fee_rule(rules, "card", "domestic").rate_bps == 200
    assert resolve_fee_rule(rules, "upi", "domestic").rate_bps == 200
    assert resolve_fee_rule(rules, "card", "international").rate_bps == 350


@pytest.mark.parametrize(("instrument", "scope"), [("upi", "international"), (None, "domestic")])
def test_no_covering_rule_is_an_error(config_dir: Path, instrument: str | None, scope: str) -> None:
    with pytest.raises(NoFeeRuleError):
        resolve_fee_rule(load(config_dir), instrument, scope)


def test_the_more_constrained_rule_wins_whatever_the_file_order(config_dir: Path) -> None:
    catch_all = fee_rule({}, 999)
    scoped = fee_rule({"scope": "domestic"}, 555)
    edit(config_dir, lambda d: d["fees"].insert(0, catch_all))
    edit(config_dir, lambda d: d["fees"].append(scoped))
    rules = load(config_dir)
    assert resolve_fee_rule(rules, "card", "domestic").rate_bps == 200  # two fields
    assert resolve_fee_rule(rules, "wallet", "domestic").rate_bps == 555  # one field
    assert resolve_fee_rule(rules, "wallet", "international").rate_bps == 999  # none


@pytest.mark.parametrize(
    "extra",
    [
        [fee_rule({"instrument": ["upi"], "scope": "domestic"}, 150)],
        [fee_rule({"instrument": "card", "scope": "international"}, 350)],  # an exact twin
        [fee_rule({"instrument": ["wallet"]}, 1), fee_rule({"scope": "international"}, 2)],
        [fee_rule({}, 1), fee_rule({}, 2)],
    ],
)
def test_equally_specific_overlapping_rules_are_refused_at_load(
    config_dir: Path, extra: list[dict[str, Any]]
) -> None:
    edit(config_dir, lambda d: d["fees"].extend(extra))
    with pytest.raises(RuleError, match="equally specific"):
        load(config_dir)


def test_equally_specific_rules_that_cannot_both_match_are_fine(config_dir: Path) -> None:
    extra = fee_rule({"instrument": ["wallet"], "scope": "domestic"}, 100)
    edit(config_dir, lambda d: d["fees"].append(extra))
    assert resolve_fee_rule(load(config_dir), "wallet", "domestic").rate_bps == 100


# --- the config hash -----------------------------------------------------------


def _reorder(value: Any) -> Any:  # noqa: ANN401 -- arbitrary YAML data
    """Reverse every mapping's key order and every order-free list."""
    if isinstance(value, dict):
        return {key: _reorder(value[key]) for key in reversed(list(value))}
    if isinstance(value, list):
        return [_reorder(item) for item in reversed(value)]
    return value


def test_the_hash_ignores_comments_key_order_and_list_order(config_dir: Path) -> None:
    before = config_hash(load(config_dir))
    path = rule_path(config_dir)
    path.write_text("# a new comment\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    assert config_hash(load(config_dir)) == before

    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump(_reorder(document), sort_keys=False), encoding="utf-8")
    assert config_hash(load(config_dir)) == before
    assert re.fullmatch(r"[0-9a-f]{64}", before)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("fees.0.rate_bps", 201),
        ("fees.0.tax.base", "gross"),
        ("fees.0.rounding.mode", "half_even"),
        ("chargeback.fixed_fee_minor", 150001),
        ("settlement.cutoff_local", "22:00"),
        ("tolerances.rounding_absorb_minor", 3),
        ("policy.escalate_after_days", 4),
    ],
)
def test_the_hash_moves_with_any_value(config_dir: Path, path: str, value: object) -> None:
    before = config_hash(load(config_dir))
    edit(config_dir, lambda d: _set(d, path, value))
    assert config_hash(load(config_dir)) != before


def test_the_hash_covers_the_holiday_file(config_dir: Path) -> None:
    before = config_hash(load(config_dir))
    holidays = config_dir / "holidays" / "in-2026.yaml"
    holidays.write_text(
        holidays.read_text(encoding="utf-8") + "\n  - 2026-11-09\n", encoding="utf-8"
    )
    assert config_hash(load(config_dir)) != before


# --- publishing, against an in-memory store ------------------------------------


class MemoryStore:
    def __init__(self) -> None:
        self.hashes: dict[tuple[str, str], str] = {}

    def insert_if_absent(
        self, rule_set_id: str, version: str, config_hash: str, resolved: Mapping[str, object]
    ) -> str:
        return self.hashes.setdefault((rule_set_id, version), config_hash)


def test_publishing_twice_is_fine_and_an_edit_in_place_is_refused(config_dir: Path) -> None:
    store = MemoryStore()
    first = publish(load(config_dir), store)
    assert publish(load(config_dir), store) == first

    edit(config_dir, lambda d: _set(d, "fees.0.rate_bps", 250))
    changed = config_hash(load(config_dir))
    with pytest.raises(RuleSetModifiedError) as refused:
        publish(load(config_dir), store)
    assert first in str(refused.value)
    assert changed in str(refused.value)
    assert "razorpay-domestic@2026.12.02" in str(refused.value)

    edit(config_dir, lambda d: _set(d, "rule_set.version", "2026.12.03"))
    publish(load(config_dir), store)  # a new version is the way to change a rule
