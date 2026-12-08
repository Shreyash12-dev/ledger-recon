"""Synthetic reconciliation data with ground-truth labels: the project's test oracle.

Generates one business date D of data across all three sources, plus a
labels.json naming every injected anomaly. Determinism matters more than
realism: the same arguments produce byte-identical files.

The world being simulated
-------------------------
* ``--txns`` captures happen on D, local time in the settlement timezone. All of
  them happen before the cutoff except the TIMING_CUTOFF ones.
* The gateway nets fee and tax per transaction, using the rule set in
  ``config/gateways/`` and ``recon.money.apply_bps``. Its report covers D's
  captures, refunds and chargebacks, each with the payout it settled in.
* D's cycle is paid out in payouts of about ``txns_per_payout`` members,
  initiated on ``business_days_after(D, lag_days, holidays)`` and credited that
  same day.
* The bank statement holds one credit per payout, minus the TIMING_BANK ones,
  plus BANK_CHARGE debits and UNIDENTIFIED credits.

Conventions
-----------
* Amounts are signed minor units written with ``recon.money.format_amount``:
  money into the company is positive. Gateway fee and tax are positive
  deductions; refund and chargeback gross and net are negative.
* Gateway gross, fee, tax and net are in ``settle_currency``. On an
  international row ``currency`` is the card currency, and the ledger books the
  card-currency amount with its own ``booked_rate``.
* Rates (``conv_rate``, ``booked_rate``) are basis points written at scale
  10,000, so 88.40 is the integer 884000 written as "88.4000".
* UTC timestamps end in ``Z``; ledger times are local wall-clock text plus a tz
  column. All of them come from ``recon.clock``.
* Natural keys: ``ledger:<system>:<entry_id>``, ``gw:<system>:<payment_id>``,
  ``payout:<system>:<utr>``, ``bank:<system>:<stmt_ref>``.

labels.json
-----------
One record per anomaly: ``cause``, ``subjects`` (natural keys of the records
that make up the break, all present in the files), ``references`` (related
records that explain it; a CHARGEBACK's original capture is outside today's
files), ``expected_delta_minor``, ``note`` and a ``detail`` object.

``pairs`` is the other half of the truth: every ledger row and gateway line
that describe the same money (leg ``ledger_gateway``), and every payout and the
bank line that credits it (leg ``payout_bank``). A pair can still disagree:
its records may also be the subjects of an anomaly. A duplicate ledger row, a
chargeback with no ledger row, a payout still awaiting credit and an
unexplained bank line belong to no pair.

``ref_damage`` lists ledger captures whose ``payment_ref`` was written wrong on
purpose (hard days only): ``kind`` is missing, truncated or case_mangled,
``subject`` the ledger row, ``counterpart`` its true gateway line, and
``written_ref`` the text the file carries. These are not anomalies: the pair
still agrees, it can just no longer be found by identifier (except a
case-mangled one, which ingest case-folds back).

Determinism
-----------
One ``random.Random``, seeded from the date and ``--seed``, drives every choice.
Output order comes from lists built in a fixed sequence and from explicit sorts,
never from iterating a set or a dict, so string hash randomisation cannot change
a byte.
"""

from __future__ import annotations

import csv
import itertools
import json
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
import yaml

from recon.clock import (
    add_days,
    add_seconds,
    business_days_after,
    format_date,
    format_local,
    format_utc,
    is_after_cutoff,
    to_utc,
)
from recon.money import RoundMode, apply_bps, format_amount

CAUSES = (
    "FEE",
    "FEE_TAX",
    "REFUND_PARTIAL",
    "CHARGEBACK",
    "TIMING_CUTOFF",
    "TIMING_BANK",
    "FX_RATE",
    "ROUNDING",
    "DUPLICATE",
    "BANK_CHARGE",
    "UNIDENTIFIED",
)

# Causes that each consume one of the day's --txns captures.
CAPTURE_CAUSES = (
    "FEE",
    "FEE_TAX",
    "REFUND_PARTIAL",
    "TIMING_CUTOFF",
    "FX_RATE",
    "ROUNDING",
    "DUPLICATE",
)

LEDGER_COLUMNS = (
    "entry_id",
    "order_id",
    "payment_ref",
    "amount",
    "currency",
    "instrument",
    "scope",
    "event_type",
    "occurred_at_local",
    "tz",
    "booked_rate",
)
GATEWAY_TXN_COLUMNS = (
    "payment_id",
    "order_id",
    "gross",
    "fee",
    "tax",
    "net",
    "currency",
    "settle_currency",
    "conv_rate",
    "instrument",
    "scope",
    "event_type",
    "payout_utr",
    "captured_at",
    "settled_at",
)
GATEWAY_PAYOUT_COLUMNS = (
    "utr",
    "gross",
    "fee",
    "tax",
    "adjustment",
    "net",
    "txn_count",
    "initiated_at",
    "expected_credit_date",
)
BANK_COLUMNS = ("stmt_ref", "utr", "amount", "narration", "value_date")

BPS_SCALE = 10_000  # basis points per unit; rates are written at this scale
ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
ID_LENGTH = 14
DAMAGE_KINDS = ("case_mangled", "missing", "truncated")
INTERNATIONAL_INSTRUMENT = "card"
HOURS_PER_DAY = 24
MINUTES_PER_HOUR = 60
SECONDS_PER_MINUTE = 60


class Difficulty(StrEnum):
    EASY = "easy"
    NORMAL = "normal"
    HARD = "hard"


class GenerationError(Exception):
    """Configuration or arguments the generator cannot honour."""


# --- configuration -------------------------------------------------------------


def _mapping(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GenerationError(f"{where}: expected a mapping")
    return {str(k): v for k, v in value.items()}


def _int(section: dict[str, object], key: str, where: str) -> int:
    value = section.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise GenerationError(f"{where}.{key}: expected an integer, got {value!r}")
    return value


def _str(section: dict[str, object], key: str, where: str) -> str:
    value = section.get(key)
    if not isinstance(value, str):
        raise GenerationError(f"{where}.{key}: expected a string, got {value!r}")
    return value


def _bool(section: dict[str, object], key: str, where: str) -> bool:
    value = section.get(key)
    if not isinstance(value, bool):
        raise GenerationError(f"{where}.{key}: expected true or false, got {value!r}")
    return value


def _range(section: dict[str, object], key: str, where: str) -> tuple[int, int]:
    bounds = _mapping(section.get(key), f"{where}.{key}")
    low, high = _int(bounds, "min", f"{where}.{key}"), _int(bounds, "max", f"{where}.{key}")
    if low > high:
        raise GenerationError(f"{where}.{key}: min is above max")
    return low, high


def _mode(text: str, where: str) -> RoundMode:
    try:
        return RoundMode(text)
    except ValueError as exc:
        raise GenerationError(f"{where}: unknown rounding mode {text!r}") from exc


def _time(text: str, where: str) -> time:
    try:
        return time.fromisoformat(text)
    except ValueError as exc:
        raise GenerationError(f"{where}: not a time of day: {text!r}") from exc


def _load_yaml(path: Path) -> dict[str, object]:
    return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), str(path))


@dataclass(frozen=True)
class Charge:
    """A fee in basis points of gross plus a fixed part, and tax on the fee or the gross."""

    rate_bps: int
    fixed_minor: int
    tax_bps: int
    tax_on_gross: bool
    mode: RoundMode

    def fee_and_tax(self, gross: int) -> tuple[int, int]:
        fee = apply_bps(gross, self.rate_bps, self.mode) + self.fixed_minor
        tax = apply_bps(gross if self.tax_on_gross else fee, self.tax_bps, self.mode)
        return fee, tax

    def tax_with(self, gross: int, fee: int, mode: RoundMode) -> int:
        return apply_bps(gross if self.tax_on_gross else fee, self.tax_bps, mode)


def _charge(section: dict[str, object], where: str, *, rate: bool) -> Charge:
    tax = _mapping(section.get("tax"), f"{where}.tax")
    base = _str(tax, "base", f"{where}.tax")
    if base not in {"fee", "gross"}:
        raise GenerationError(f"{where}.tax.base: expected fee or gross, got {base!r}")
    rounding = _mapping(section.get("rounding"), f"{where}.rounding")
    return Charge(
        rate_bps=_int(section, "rate_bps", where) if rate else 0,
        fixed_minor=_int(section, "fixed_minor" if rate else "fixed_fee_minor", where),
        tax_bps=_int(tax, "rate_bps", f"{where}.tax"),
        tax_on_gross=base == "gross",
        mode=_mode(_str(rounding, "mode", f"{where}.rounding"), f"{where}.rounding.mode"),
    )


@dataclass(frozen=True)
class FeeRule:
    instruments: tuple[str, ...]
    scope: str
    charge: Charge


@dataclass(frozen=True)
class Knobs:
    txns_per_payout: int
    default_cause_count: int
    chargeback_age_days: int
    identical_amount_run: int
    split_refunds: bool
    tricky_narration: bool
    damaged_ref_per_10000: int


@dataclass(frozen=True)
class Settings:
    rule_set_id: str
    rule_version: str
    currency: str
    scale: int
    fee_rules: tuple[FeeRule, ...]
    chargeback: Charge
    cutoff: time
    timezone: str
    lag_days: int
    lag_business: bool
    holidays: frozenset[date]
    ledger_system: str
    gateway_system: str
    bank_system: str
    amount_range: tuple[int, int]
    instrument_weights: tuple[tuple[str, int], ...]
    international_per_10000: int
    fx_currency: str
    fx_units: tuple[int, int]
    fx_gateway_rate: int
    fx_book_rate: int
    fx_mode: RoundMode
    payout_local: time
    refund_share: tuple[int, int]
    duplicate_delay: tuple[int, int]
    bank_charge: int
    bank_charge_tax_bps: int
    bank_charge_mode: RoundMode
    unidentified_range: tuple[int, int]
    damage_weights: tuple[tuple[str, int], ...]
    truncate_to: int
    knobs: tuple[tuple[Difficulty, Knobs], ...]

    def fee_rule(self, instrument: str, scope: str) -> Charge:
        matches = [
            r.charge for r in self.fee_rules if instrument in r.instruments and r.scope == scope
        ]
        if len(matches) != 1:
            raise GenerationError(f"{len(matches)} fee rules match {instrument}/{scope}")
        return matches[0]

    def knobs_for(self, difficulty: Difficulty) -> Knobs:
        for name, knobs in self.knobs:
            if name is difficulty:
                return knobs
        raise GenerationError(f"no difficulty settings for {difficulty}")


def load_settings(config_dir: Path) -> Settings:
    world = _load_yaml(config_dir.joinpath("synthetic.yaml"))
    rules = _load_yaml(config_dir.joinpath(_str(world, "rules", "synthetic")))
    rule_set = _mapping(rules.get("rule_set"), "rule_set")
    settlement = _mapping(rules.get("settlement"), "settlement")
    holidays_doc = _load_yaml(config_dir.joinpath(_str(settlement, "holidays_ref", "settlement")))
    holidays = holidays_doc.get("holidays")
    if not isinstance(holidays, list) or not all(
        isinstance(h, date) and not isinstance(h, datetime) for h in holidays
    ):
        raise GenerationError("holidays: expected a list of dates")

    fee_rules = []
    raw_fees = rules.get("fees")
    if not isinstance(raw_fees, list):
        raise GenerationError("fees: expected a list")
    for index, raw in enumerate(raw_fees):
        where = f"fees[{index}]"
        rule = _mapping(raw, where)
        applies = _mapping(rule.get("applies_to"), f"{where}.applies_to")
        instruments = applies.get("instrument")
        if not isinstance(instruments, list) or not all(isinstance(i, str) for i in instruments):
            raise GenerationError(f"{where}.applies_to.instrument: expected a list of names")
        fee_rules.append(
            FeeRule(
                instruments=tuple(instruments),
                scope=_str(applies, "scope", f"{where}.applies_to"),
                charge=_charge(rule, where, rate=True),
            )
        )

    sources = _mapping(world.get("sources"), "sources")
    capture = _mapping(world.get("capture"), "capture")
    weights = _mapping(capture.get("instrument_weights"), "capture.instrument_weights")
    fx = _mapping(world.get("fx"), "fx")
    bank = _mapping(world.get("bank"), "bank")
    difficulty = _mapping(world.get("difficulty"), "difficulty")
    knobs = []
    for level in Difficulty:
        section = _mapping(difficulty.get(level.value), f"difficulty.{level.value}")
        where = f"difficulty.{level.value}"
        knobs.append(
            (
                level,
                Knobs(
                    txns_per_payout=_int(section, "txns_per_payout", where),
                    default_cause_count=_int(section, "default_cause_count", where),
                    chargeback_age_days=_int(section, "chargeback_age_days", where),
                    identical_amount_run=_int(section, "identical_amount_run", where),
                    split_refunds=_bool(section, "split_refunds", where),
                    tricky_narration=_bool(section, "tricky_narration", where),
                    damaged_ref_per_10000=_int(section, "damaged_ref_per_10000", where),
                ),
            )
        )

    damage = _mapping(world.get("reference_damage"), "reference_damage")
    damage_weights = _mapping(damage.get("kind_weights"), "reference_damage.kind_weights")
    unknown = sorted(set(damage_weights) - set(DAMAGE_KINDS))
    if unknown:
        raise GenerationError(f"reference_damage.kind_weights: unknown kind(s) {unknown}")

    calendar_kind = _str(settlement, "lag_calendar", "settlement")
    if calendar_kind not in {"business", "calendar"}:
        raise GenerationError(f"settlement.lag_calendar: unknown value {calendar_kind!r}")

    return Settings(
        rule_set_id=_str(rule_set, "id", "rule_set"),
        rule_version=_str(rule_set, "version", "rule_set"),
        currency=_str(rule_set, "currency", "rule_set"),
        scale=_int(rule_set, "minor_unit_scale", "rule_set"),
        fee_rules=tuple(fee_rules),
        chargeback=_charge(
            _mapping(rules.get("chargeback"), "chargeback"), "chargeback", rate=False
        ),
        cutoff=_time(_str(settlement, "cutoff_local", "settlement"), "settlement.cutoff_local"),
        timezone=_str(settlement, "timezone", "settlement"),
        lag_days=_int(settlement, "lag_days", "settlement"),
        lag_business=calendar_kind == "business",
        holidays=frozenset(holidays),
        ledger_system=_str(sources, "ledger", "sources"),
        gateway_system=_str(sources, "gateway", "sources"),
        bank_system=_str(sources, "bank", "sources"),
        amount_range=_range(capture, "amount_minor", "capture"),
        # Sorted by name, so the weighted pick never depends on YAML key order.
        instrument_weights=tuple(
            sorted((name, _int(weights, name, "capture.instrument_weights")) for name in weights)
        ),
        international_per_10000=_int(capture, "international_card_per_10000", "capture"),
        fx_currency=_str(fx, "currency", "fx"),
        fx_units=_range(fx, "units_minor", "fx"),
        fx_gateway_rate=_int(fx, "gateway_rate_bps", "fx"),
        fx_book_rate=_int(fx, "book_rate_bps", "fx"),
        fx_mode=_mode(_str(fx, "rounding", "fx"), "fx.rounding"),
        payout_local=_time(
            _str(_mapping(world.get("payout"), "payout"), "initiated_local", "payout"),
            "payout.initiated_local",
        ),
        refund_share=_range(_mapping(world.get("refund"), "refund"), "share_bps", "refund"),
        duplicate_delay=_range(
            _mapping(world.get("duplicate"), "duplicate"), "delay_seconds", "duplicate"
        ),
        bank_charge=_int(bank, "charge_minor", "bank"),
        bank_charge_tax_bps=_int(bank, "charge_tax_bps", "bank"),
        bank_charge_mode=_mode(_str(bank, "charge_rounding", "bank"), "bank.charge_rounding"),
        unidentified_range=_range(bank, "unidentified_minor", "bank"),
        # Sorted by name, so the weighted pick never depends on YAML key order.
        damage_weights=tuple(
            sorted(
                (name, _int(damage_weights, name, "reference_damage.kind_weights"))
                for name in damage_weights
            )
        ),
        truncate_to=_int(damage, "truncate_to_chars", "reference_damage"),
        knobs=tuple(knobs),
    )


# --- records -------------------------------------------------------------------


@dataclass(eq=False)
class Payout:
    utr: str
    members: list[Txn] = field(default_factory=list)
    split_minor: int = 0  # refund parts deducted here without a member row
    credited: bool = True

    def captures(self) -> list[Txn]:
        return [t for t in self.members if t.event_type == "capture"]

    @property
    def gross(self) -> int:
        return sum(t.gross for t in self.captures())

    @property
    def fee(self) -> int:
        return sum(t.fee for t in self.captures())

    @property
    def tax(self) -> int:
        return sum(t.tax for t in self.captures())

    @property
    def adjustment(self) -> int:
        others = sum(t.net for t in self.members if t.event_type != "capture")
        return others + self.split_minor

    @property
    def net(self) -> int:
        return self.gross - self.fee - self.tax + self.adjustment


@dataclass(eq=False)
class Txn:
    """A gateway report row. ``fee`` and ``tax`` are what was actually withheld."""

    payment_id: str
    order_id: str
    event_type: str
    instrument: str
    scope: str
    currency: str
    wall: datetime
    gross: int = 0
    fee: int = 0
    tax: int = 0
    reported_fee: int = 0
    reported_tax: int = 0
    conv_rate: int | None = None
    settles: bool = True
    payout: Payout | None = None

    @property
    def net(self) -> int:
        return self.gross - self.fee - self.tax


@dataclass(eq=False)
class LedgerEntry:
    entry_id: str
    order_id: str
    payment_ref: str
    event_type: str
    instrument: str
    scope: str
    currency: str
    wall: datetime
    amount: int = 0
    booked_rate: int | None = None


@dataclass(eq=False)
class BankLine:
    utr: str
    amount: int
    narration: str
    stmt_ref: str = ""


@dataclass(eq=False)
class Capture:
    txn: Txn
    entry: LedgerEntry
    tagged: bool = False  # part of an anomaly, so not reused for another


Record = Txn | LedgerEntry | Payout | BankLine


@dataclass(eq=False)
class Anomaly:
    cause: str
    subjects: list[Record]
    delta: int
    note: str
    references: list[Record] = field(default_factory=list)
    outside_references: list[str] = field(default_factory=list)
    detail: dict[str, object] = field(default_factory=dict)
    split_refund: Txn | None = None
    split: list[tuple[Payout, int]] = field(default_factory=list)


# --- the builder ----------------------------------------------------------------


Injector = Callable[["Builder"], Anomaly]


class Builder:
    """Builds one day. Every random choice goes through ``self.rng``, in a fixed order."""

    def __init__(  # noqa: PLR0913, PLR0917 -- the run's identity is these six values
        self,
        settings: Settings,
        business_date: date,
        txns: int,
        seed: int,
        difficulty: Difficulty,
        counts: dict[str, int],
    ) -> None:
        self.s = settings
        self.day = business_date
        self.txns = txns
        self.seed = seed
        self.difficulty = difficulty
        self.knobs = settings.knobs_for(difficulty)
        self.counts = counts
        # Seeded by date and seed, so two days never share an id. String seeding is
        # stable across processes: it does not use Python's randomised hash().
        stamp = format_date(business_date)
        self.rng = random.Random(f"{stamp}:{seed}")  # noqa: S311 -- not cryptography
        self.day_stamp = stamp.replace("-", "")
        self.used_ids: set[str] = set()  # membership only, never iterated
        self.entry_seq = 0
        self.captures: list[Capture] = []
        self.pool: list[Capture] = []
        self.extra_txns: list[Txn] = []
        self.extra_entries: list[LedgerEntry] = []
        self.payouts: list[Payout] = []
        self.bank: list[BankLine] = []
        self.anomalies: list[Anomaly] = []
        self.pairs: list[tuple[str, Record, Record]] = []  # (leg, one side, the other)
        self.damage: list[tuple[str, LedgerEntry, Txn]] = []  # (kind, damaged row, true txn)
        holidays = set(settings.holidays)
        self.credit_date = (
            business_days_after(business_date, settings.lag_days, holidays)
            if settings.lag_business
            else add_days(business_date, settings.lag_days)
        )
        self.initiated_text = self.utc_text(
            datetime.combine(self.credit_date, settings.payout_local)
        )

    # -- small helpers

    def money(self, amount: int) -> str:
        return format_amount(amount, self.s.scale)

    def utc_text(self, wall: datetime) -> str:
        return format_utc(to_utc(format_local(wall), self.s.timezone))

    def new_id(self, prefix: str) -> str:
        while True:
            body = "".join(self.rng.choice(ID_ALPHABET) for _ in range(ID_LENGTH))
            candidate = prefix + body
            if candidate not in self.used_ids:
                self.used_ids.add(candidate)
                return candidate

    def new_entry_id(self) -> str:
        self.entry_seq += 1
        return f"le_{self.day_stamp}_{self.entry_seq:07d}"

    def pick_instrument(self) -> str:
        return self.pick_weighted(self.s.instrument_weights, "instrument")

    def pick_weighted(self, weights: tuple[tuple[str, int], ...], what: str) -> str:
        total = sum(weight for _, weight in weights)
        if total <= 0:
            raise GenerationError(f"{what} weights are empty")
        point = self.rng.randrange(total)
        for name, weight in weights:
            if point < weight:
                return name
            point -= weight
        raise GenerationError(f"{what} weights are empty")

    def random_wall(self, *, after_cutoff: bool) -> datetime:
        while True:
            wall = datetime.combine(
                self.day,
                time(
                    self.rng.randrange(HOURS_PER_DAY),
                    self.rng.randrange(MINUTES_PER_HOUR),
                    self.rng.randrange(SECONDS_PER_MINUTE),
                ),
            )
            if is_after_cutoff(wall, self.s.cutoff) is not after_cutoff:
                continue
            try:
                self.utc_text(wall)  # a local time skipped by DST cannot be used
            except ValueError:
                continue
            return wall

    def domestic_gross(self) -> int:
        return self.rng.randint(*self.s.amount_range)

    def price(self, txn: Txn) -> None:
        fee, tax = self.s.fee_rule(txn.instrument, txn.scope).fee_and_tax(txn.gross)
        txn.fee = txn.reported_fee = fee
        txn.tax = txn.reported_tax = tax

    # -- captures

    def new_capture(self) -> Capture:
        instrument = self.pick_instrument()
        international = (
            instrument == INTERNATIONAL_INSTRUMENT
            and self.rng.randrange(BPS_SCALE) < self.s.international_per_10000
        )
        order_id = self.new_id("order_")
        payment_id = self.new_id("pay_")
        wall = self.random_wall(after_cutoff=False)
        txn = Txn(payment_id, order_id, "capture", instrument, "", self.s.currency, wall)
        entry = LedgerEntry(
            self.new_entry_id(), order_id, payment_id, "capture", instrument, "", "", wall
        )
        capture = Capture(txn, entry)
        self.pairs.append(("ledger_gateway", entry, txn))
        if international:
            self.set_international(capture, self.s.fx_gateway_rate)
        else:
            self.set_domestic(capture, self.domestic_gross())
        return capture

    def set_domestic(self, capture: Capture, gross: int) -> None:
        txn, entry = capture.txn, capture.entry
        txn.scope = entry.scope = "domestic"
        txn.currency = entry.currency = self.s.currency
        txn.conv_rate = entry.booked_rate = None
        txn.gross = entry.amount = gross
        self.price(txn)

    def set_international(self, capture: Capture, book_rate: int) -> None:
        txn, entry = capture.txn, capture.entry
        units = self.rng.randint(*self.s.fx_units)
        txn.instrument = entry.instrument = INTERNATIONAL_INSTRUMENT
        txn.scope = entry.scope = "international"
        txn.currency = entry.currency = self.s.fx_currency
        txn.conv_rate = self.s.fx_gateway_rate
        entry.booked_rate = book_rate
        entry.amount = units
        txn.gross = apply_bps(units, self.s.fx_gateway_rate, self.s.fx_mode)
        self.price(txn)

    def take(self) -> Capture:
        if not self.pool:
            raise GenerationError("ran out of captures to turn into anomalies")
        capture = self.pool.pop()
        capture.tagged = True
        return capture

    def take_domestic(self) -> Capture:
        capture = self.take()
        if capture.txn.scope != "domestic":
            self.set_domestic(capture, self.domestic_gross())
        return capture

    def add_entry(self, template: LedgerEntry, **changes: object) -> LedgerEntry:
        entry = LedgerEntry(
            entry_id=self.new_entry_id(),
            order_id=template.order_id,
            payment_ref=template.payment_ref,
            event_type=template.event_type,
            instrument=template.instrument,
            scope=template.scope,
            currency=template.currency,
            wall=template.wall,
            amount=template.amount,
            booked_rate=template.booked_rate,
        )
        for name, value in sorted(changes.items()):
            setattr(entry, name, value)
        self.extra_entries.append(entry)
        return entry

    # -- the run

    def check_budget(self) -> None:
        needed = sum(self.counts[c] for c in CAPTURE_CAUSES) + self.knobs.identical_amount_run
        if needed > self.txns:
            raise GenerationError(
                f"{needed} captures are needed for the requested anomalies, "
                f"but --txns is {self.txns}"
            )

    def build(self) -> None:
        self.check_budget()
        self.captures = [self.new_capture() for _ in range(self.txns)]
        self.pool = list(self.captures)
        self.rng.shuffle(self.pool)
        for cause in CAUSES:
            inject = CAPTURE_STAGE.get(cause)
            if inject is not None:
                self.anomalies.extend(inject(self) for _ in range(self.counts[cause]))
        self.settle()
        self.apply_identical_run()
        self.apply_splits()
        for payout in self.payouts:
            if payout.net <= 0:
                raise GenerationError(f"payout {payout.utr} nets to {self.money(payout.net)}")
        for cause in CAUSES:
            inject = BANK_STAGE.get(cause)
            if inject is not None:
                self.anomalies.extend(inject(self) for _ in range(self.counts[cause]))
        self.credit_payouts()
        self.number_bank_lines()
        self.damage_references()

    def settle(self) -> None:
        members = [c.txn for c in self.captures if c.txn.settles]
        members += [t for t in self.extra_txns if t.settles]
        if not members:
            raise GenerationError("no transaction settles in this cycle")
        self.rng.shuffle(members)
        # About txns_per_payout members each, but never too few payouts for the
        # anomalies: one per TIMING_BANK plus one that is credited, and two for
        # a split refund to span.
        count = max(
            len(range(0, len(members), self.knobs.txns_per_payout)),
            self.counts["TIMING_BANK"] + 1,
            2 if self.knobs.split_refunds else 1,
        )
        if count > len(members):
            raise GenerationError(f"{count} payouts are needed but only {len(members)} txns settle")
        self.payouts = [Payout(self.new_id("utr_")) for _ in range(count)]
        # Round-robin keeps payouts the same size, so none is a sliver.
        for payout, txn in zip(itertools.cycle(self.payouts), members, strict=False):
            payout.members.append(txn)
            txn.payout = payout

    def apply_identical_run(self) -> None:
        run = self.knobs.identical_amount_run
        if not run:
            return
        payout = self.payouts[0]
        candidates = [
            c
            for c in self.captures
            if c.txn.payout is payout and not c.tagged and c.txn.scope == "domestic"
        ][:run]
        if len(candidates) < run:
            raise GenerationError(f"payout {payout.utr} has too few captures for {run} identical")
        gross = candidates[0].txn.gross
        for capture in candidates:
            self.set_domestic(capture, gross)

    def apply_splits(self) -> None:
        for anomaly in self.anomalies:
            refund = anomaly.split_refund
            if refund is None:
                continue
            if len(self.payouts) < 2:
                raise GenerationError("a split refund needs at least two payouts")
            first, second = self.rng.sample(self.payouts, 2)
            whole = -refund.gross
            first_part = self.rng.randint(1, whole - 1)
            parts = [(first, -first_part), (second, first_part - whole)]
            for payout, part in parts:
                payout.split_minor += part
            anomaly.split = parts

    def credit_payouts(self) -> None:
        tricky = self.knobs.tricky_narration
        for payout in self.payouts:
            if not payout.credited:
                continue
            narration = f"NEFT CR {self.s.gateway_system.upper()} {payout.utr}"
            if tricky:
                narration = (
                    f'NEFT CR, "{self.s.gateway_system.upper()}" settlement\nREF {payout.utr}'
                )
                tricky = False
            line = BankLine(payout.utr, payout.net, narration)
            self.bank.append(line)
            self.pairs.append(("payout_bank", payout, line))
        if tricky:
            raise GenerationError("no credited payout to carry the tricky narration")

    def number_bank_lines(self) -> None:
        self.rng.shuffle(self.bank)
        # Two business dates can share a credit date, so the ref carries both.
        credit = format_date(self.credit_date).replace("-", "")
        for seq, line in enumerate(self.bank, start=1):
            line.stmt_ref = f"{self.s.bank_system}_{credit}_{self.day_stamp}_{seq:05d}"

    def damage_references(self) -> None:
        """Write a share of clean domestic captures' payment_ref wrong.

        Runs last, so on a day with no damage configured no random draw is
        made and every other byte is as it would be without this step. The true
        pairing is untouched: only the text the ledger file carries changes.
        """
        count = apply_bps(self.txns, self.knobs.damaged_ref_per_10000, RoundMode.FLOOR)
        if not count:
            return
        clean = [c for c in self.captures if not c.tagged and c.txn.scope == "domestic"]
        if count > len(clean):
            raise GenerationError(f"{count} damaged references wanted, {len(clean)} clean captures")
        for capture in self.rng.sample(clean, count):
            kind = self.pick_weighted(self.s.damage_weights, "reference_damage.kind")
            true_id = capture.txn.payment_id
            if kind == "missing":
                written = ""
            elif kind == "truncated":
                if self.s.truncate_to >= len(true_id):
                    raise GenerationError(
                        f"truncating {true_id!r} to {self.s.truncate_to} keeps it"
                    )
                written = true_id[: self.s.truncate_to]
            else:
                written = true_id.upper()
            capture.entry.payment_ref = written
            self.damage.append((kind, capture.entry, capture.txn))

    # -- output

    def key(self, record: Record) -> str:
        if isinstance(record, LedgerEntry):
            return f"ledger:{self.s.ledger_system}:{record.entry_id}"
        if isinstance(record, Txn):
            return self.gateway_key(record.payment_id)
        if isinstance(record, Payout):
            return f"payout:{self.s.gateway_system}:{record.utr}"
        return f"bank:{self.s.bank_system}:{record.stmt_ref}"

    def gateway_key(self, payment_id: str) -> str:
        return f"gw:{self.s.gateway_system}:{payment_id}"

    def rate_text(self, rate: int | None) -> str:
        return "" if rate is None else format_amount(rate, BPS_SCALE)

    def ledger_rows(self) -> list[list[str]]:
        entries = [c.entry for c in self.captures] + self.extra_entries
        rows = [
            [
                e.entry_id,
                e.order_id,
                e.payment_ref,
                self.money(e.amount),
                e.currency,
                e.instrument,
                e.scope,
                e.event_type,
                format_local(e.wall),
                self.s.timezone,
                self.rate_text(e.booked_rate),
            ]
            for e in entries
        ]
        return sorted(rows, key=lambda r: (r[8], r[0]))

    def gateway_rows(self) -> list[list[str]]:
        txns = [c.txn for c in self.captures] + self.extra_txns
        rows = [
            [
                t.payment_id,
                t.order_id,
                self.money(t.gross),
                self.money(t.reported_fee),
                self.money(t.reported_tax),
                self.money(t.net),
                t.currency,
                self.s.currency,
                self.rate_text(t.conv_rate),
                t.instrument,
                t.scope,
                t.event_type,
                t.payout.utr if t.payout else "",
                self.utc_text(t.wall),
                self.initiated_text if t.payout else "",
            ]
            for t in txns
        ]
        return sorted(rows, key=lambda r: (r[13], r[0]))

    def payout_rows(self) -> list[list[str]]:
        rows = [
            [
                p.utr,
                self.money(p.gross),
                self.money(p.fee),
                self.money(p.tax),
                self.money(p.adjustment),
                self.money(p.net),
                str(len(p.members)),
                self.initiated_text,
                format_date(self.credit_date),
            ]
            for p in self.payouts
        ]
        return sorted(rows, key=lambda r: r[0])

    def bank_rows(self) -> list[list[str]]:
        rows = [
            [b.stmt_ref, b.utr, self.money(b.amount), b.narration, format_date(self.credit_date)]
            for b in self.bank
        ]
        return sorted(rows, key=lambda r: r[0])

    def label(self, anomaly: Anomaly) -> dict[str, object]:
        detail = dict(anomaly.detail)
        if anomaly.split:
            detail["split"] = sorted(
                ({"payout": self.key(p), "allocated_minor": part} for p, part in anomaly.split),
                key=lambda item: str(item["payout"]),
            )
        references = [self.key(r) for r in anomaly.references] + anomaly.outside_references
        return {
            "cause": anomaly.cause,
            "subjects": sorted(self.key(r) for r in anomaly.subjects),
            "references": sorted(references),
            "expected_delta_minor": anomaly.delta,
            "note": anomaly.note,
            "detail": detail,
        }

    def labels(self) -> dict[str, object]:
        labelled = [(CAUSES.index(a.cause), self.label(a)) for a in self.anomalies]
        labelled.sort(key=lambda item: (item[0], item[1]["subjects"]))
        return {
            "business_date": format_date(self.day),
            "seed": self.seed,
            "txns": self.txns,
            "difficulty": self.difficulty.value,
            "rule_set": {"id": self.s.rule_set_id, "version": self.s.rule_version},
            "anomalies": [label for _, label in labelled],
            "ref_damage": sorted(
                (
                    {
                        "kind": kind,
                        "subject": self.key(entry),
                        "counterpart": self.key(txn),
                        "written_ref": entry.payment_ref,
                    }
                    for kind, entry, txn in self.damage
                ),
                key=lambda item: item["subject"],
            ),
            "pairs": sorted(
                (
                    {"leg": leg, "keys": sorted([self.key(a), self.key(b)])}
                    for leg, a, b in self.pairs
                ),
                key=lambda pair: (str(pair["leg"]), list(pair["keys"])),
            ),
        }


# --- anomaly injectors, one per cause ----------------------------------------------


def inject_fee(b: Builder) -> Anomaly:
    """The gateway withholds its fee but its line reports fee and tax as zero."""
    capture = b.take_domestic()
    txn = capture.txn
    txn.tax = 0  # only the fee was withheld on this line
    txn.reported_fee = txn.reported_tax = 0
    return Anomaly(
        "FEE",
        [capture.entry, txn],
        delta=-txn.fee,
        note=(
            f"Gateway line reports no fee, yet net {b.money(txn.net)} is gross "
            f"{b.money(txn.gross)} less a fee of {b.money(txn.fee)}."
        ),
    )


def inject_fee_tax(b: Builder) -> Anomaly:
    """The gateway withholds fee and tax on the fee, but its line reports the tax as zero."""
    capture = b.take_domestic()
    txn = capture.txn
    txn.reported_tax = 0
    return Anomaly(
        "FEE_TAX",
        [capture.entry, txn],
        delta=-txn.tax,
        note=(
            f"Net {b.money(txn.net)} is short a further {b.money(txn.tax)}: tax on the "
            f"{b.money(txn.fee)} fee, withheld but not reported on the line."
        ),
    )


def inject_refund_partial(b: Builder) -> Anomaly:
    """Part of a settled capture is refunded and deducted from a payout.

    On a difficulty with split_refunds, the deduction is spread over two payouts
    and the refund line names neither; ``apply_splits`` allocates it later.
    """
    original = b.take_domestic()
    share = b.rng.randint(*b.s.refund_share)
    # Any whole amount below the gross will do; FLOOR keeps it under the share.
    part = apply_bps(original.txn.gross, share, RoundMode.FLOOR)
    refund_id = b.new_id("rfnd_")
    wall = b.random_wall(after_cutoff=False)
    txn = Txn(
        refund_id,
        original.txn.order_id,
        "refund",
        original.txn.instrument,
        original.txn.scope,
        original.txn.currency,
        wall,
        gross=-part,
        settles=not b.knobs.split_refunds,
    )
    b.extra_txns.append(txn)
    entry = b.add_entry(
        original.entry, payment_ref=refund_id, event_type="refund", amount=-part, wall=wall
    )
    b.pairs.append(("ledger_gateway", entry, txn))
    return Anomaly(
        "REFUND_PARTIAL",
        [entry, txn],
        delta=-part,
        note=(
            f"Refund of {b.money(part)} against capture {original.txn.payment_id} "
            f"of {b.money(original.txn.gross)}, deducted from a payout."
        ),
        references=[original.entry, original.txn],
        split_refund=txn if b.knobs.split_refunds else None,
    )


def inject_chargeback(b: Builder) -> Anomaly:
    """An old capture is reversed and the gateway debits it plus its chargeback fee and tax.

    The original capture predates today's files, so it is only a reference.
    """
    captured_on = add_days(b.day, -b.knobs.chargeback_age_days)
    original_gross = b.domestic_gross()
    original_id = b.new_id("pay_")
    fee, tax = b.s.chargeback.fee_and_tax(original_gross)
    txn = Txn(
        b.new_id("chbk_"),
        b.new_id("order_"),
        "chargeback",
        b.pick_instrument(),
        "domestic",
        b.s.currency,
        b.random_wall(after_cutoff=False),
        gross=-original_gross,
        fee=fee,
        tax=tax,
        reported_fee=fee,
        reported_tax=tax,
    )
    b.extra_txns.append(txn)
    return Anomaly(
        "CHARGEBACK",
        [txn],
        delta=txn.net,
        note=(
            f"Debit of {b.money(-txn.net)}: capture {original_id} of {b.money(original_gross)} "
            f"from {format_date(captured_on)}, plus a {b.money(fee)} chargeback fee "
            f"and {b.money(tax)} tax on it."
        ),
        outside_references=[b.gateway_key(original_id)],
        detail={
            "original_captured_on": format_date(captured_on),
            "original_gross_minor": original_gross,
        },
    )


def inject_timing_cutoff(b: Builder) -> Anomaly:
    """Captured after the daily cutoff, so it waits for the next settlement cycle."""
    capture = b.take_domestic()
    capture.txn.wall = capture.entry.wall = b.random_wall(after_cutoff=True)
    capture.txn.settles = False
    return Anomaly(
        "TIMING_CUTOFF",
        [capture.entry, capture.txn],
        delta=0,
        note=(
            f"Captured at {format_local(capture.entry.wall)}, after the "
            f"{b.s.cutoff.hour:02d}:{b.s.cutoff.minute:02d} cutoff: settles in the next cycle. "
            f"Amounts agree exactly."
        ),
    )


def inject_fx_rate(b: Builder) -> Anomaly:
    """An international capture booked at the company's rate, not the gateway's."""
    capture = b.take()
    b.set_international(capture, b.s.fx_book_rate)
    txn, entry = capture.txn, capture.entry
    booked = apply_bps(entry.amount, b.s.fx_book_rate, b.s.fx_mode)
    return Anomaly(
        "FX_RATE",
        [entry, txn],
        delta=txn.gross - booked,
        note=(
            f"{entry.currency} {b.money(entry.amount)} booked at "
            f"{b.rate_text(b.s.fx_book_rate)} is {b.money(booked)}; the gateway converted at "
            f"{b.rate_text(b.s.fx_gateway_rate)} to {b.money(txn.gross)}. Fee {b.money(txn.fee)} "
            f"and tax {b.money(txn.tax)} on the row are normal."
        ),
        detail={"book_rate_bps": b.s.fx_book_rate, "gateway_rate_bps": b.s.fx_gateway_rate},
    )


def inject_rounding(b: Builder) -> Anomaly:
    """The gateway rounds one line's tax with a different mode; the line stays self-consistent."""
    capture = b.take_domestic()
    rule = b.s.fee_rule(capture.txn.instrument, capture.txn.scope)
    other_mode = RoundMode.CEIL if rule.mode is RoundMode.FLOOR else RoundMode.FLOOR
    while True:  # find a gross whose tax is not a whole minor unit, so the modes disagree
        gross = b.domestic_gross()
        fee, rule_tax = rule.fee_and_tax(gross)
        other_tax = rule.tax_with(gross, fee, other_mode)
        if other_tax != rule_tax:
            break
    b.set_domestic(capture, gross)
    txn = capture.txn
    txn.tax = txn.reported_tax = other_tax
    return Anomaly(
        "ROUNDING",
        [capture.entry, txn],
        delta=rule_tax - other_tax,
        note=(
            f"Tax on the {b.money(fee)} fee rounded {other_mode.value} to {b.money(other_tax)} "
            f"where the rule's {rule.mode.value} gives {b.money(rule_tax)}."
        ),
        detail={"gateway_rounding": other_mode.value, "rule_rounding": rule.mode.value},
    )


def inject_duplicate(b: Builder) -> Anomaly:
    """A webhook delivered twice: two ledger rows for one gateway payment, seconds apart."""
    capture = b.take_domestic()
    delay = b.rng.randint(*b.s.duplicate_delay)
    second = b.add_entry(capture.entry, wall=add_seconds(capture.entry.wall, delay))
    return Anomaly(
        "DUPLICATE",
        [capture.entry, second],
        delta=-capture.entry.amount,
        note=(
            f"Ledger rows {capture.entry.entry_id} and {second.entry_id} both book payment "
            f"{capture.txn.payment_id} for {b.money(capture.entry.amount)}, {delay}s apart."
        ),
        references=[capture.txn],
    )


CAPTURE_STAGE: dict[str, Injector] = {
    "FEE": inject_fee,
    "FEE_TAX": inject_fee_tax,
    "REFUND_PARTIAL": inject_refund_partial,
    "CHARGEBACK": inject_chargeback,
    "TIMING_CUTOFF": inject_timing_cutoff,
    "FX_RATE": inject_fx_rate,
    "ROUNDING": inject_rounding,
    "DUPLICATE": inject_duplicate,
}


def inject_timing_bank(b: Builder) -> Anomaly:
    """A payout is initiated with a UTR, but its bank credit has not arrived."""
    waiting = [p for p in b.payouts if p.credited]
    if not waiting:
        raise GenerationError("more TIMING_BANK anomalies requested than there are payouts")
    payout = b.rng.choice(waiting)
    payout.credited = False
    return Anomaly(
        "TIMING_BANK",
        [payout],
        delta=-payout.net,
        note=(
            f"Payout {payout.utr} of {b.money(payout.net)} was initiated but no bank credit "
            f"carries its UTR."
        ),
    )


def inject_bank_charge(b: Builder) -> Anomaly:
    """A small bank debit, transfer charge plus tax, with no gateway counterpart."""
    charge = b.s.bank_charge
    tax = apply_bps(charge, b.s.bank_charge_tax_bps, b.s.bank_charge_mode)
    line = BankLine("", -(charge + tax), "CHARGES NEFT INWARD")
    b.bank.append(line)
    return Anomaly(
        "BANK_CHARGE",
        [line],
        delta=line.amount,
        note=f"Bank debit of {b.money(-line.amount)}: a {b.money(charge)} charge plus "
        f"{b.money(tax)} tax, with no gateway counterpart.",
    )


def inject_unidentified(b: Builder) -> Anomaly:
    """A bank credit with no UTR and an amount matching no gateway or payout net."""
    known = {p.net for p in b.payouts}  # membership only, never iterated
    known |= {c.txn.net for c in b.captures}
    known |= {t.net for t in b.extra_txns}
    known |= {line.amount for line in b.bank}
    while True:
        amount = b.rng.randint(*b.s.unidentified_range)
        if amount not in known:
            break
    line = BankLine("", amount, "IMPS CR UNKNOWN REMITTER")
    b.bank.append(line)
    return Anomaly(
        "UNIDENTIFIED",
        [line],
        delta=amount,
        note=f"Bank credit of {b.money(amount)} with no UTR and no gateway or ledger origin.",
    )


BANK_STAGE: dict[str, Injector] = {
    "TIMING_BANK": inject_timing_bank,
    "BANK_CHARGE": inject_bank_charge,
    "UNIDENTIFIED": inject_unidentified,
}


# --- writing ----------------------------------------------------------------------


def write_csv(path: Path, header: Sequence[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def write_day(builder: Builder, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out.joinpath("ledger.csv"), LEDGER_COLUMNS, builder.ledger_rows())
    write_csv(out.joinpath("gateway_txn.csv"), GATEWAY_TXN_COLUMNS, builder.gateway_rows())
    write_csv(out.joinpath("gateway_payout.csv"), GATEWAY_PAYOUT_COLUMNS, builder.payout_rows())
    write_csv(out.joinpath("bank.csv"), BANK_COLUMNS, builder.bank_rows())
    text = json.dumps(builder.labels(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    (out.joinpath("labels.json")).write_bytes(text.encode("utf-8"))  # bytes: no newline translation


def parse_causes(values: Sequence[str], default: int) -> dict[str, int]:
    counts = dict.fromkeys(CAUSES, default)
    for raw in values:
        name, separator, number = raw.partition("=")
        if not separator or name not in CAUSES or not (number.isascii() and number.isdigit()):
            raise typer.BadParameter(
                f"expected NAME=COUNT with NAME one of {', '.join(CAUSES)}; got {raw!r}",
                param_hint="--cause",
            )
        counts[name] = int(number)
    return counts


# --- CLI --------------------------------------------------------------------------

app = typer.Typer(add_completion=False, help=__doc__)


@app.command()
def main(  # noqa: PLR0913, PLR0917 -- Typer maps one parameter to each CLI option
    business_date: Annotated[str, typer.Option("--date", help="Business date, YYYY-MM-DD.")],
    out: Annotated[Path, typer.Option("--out", help="Directory to write the files into.")],
    txns: Annotated[int, typer.Option("--txns", min=1)] = 5000,
    seed: Annotated[int, typer.Option("--seed")] = 0,
    difficulty: Annotated[Difficulty, typer.Option("--difficulty")] = Difficulty.NORMAL,
    cause: Annotated[
        list[str] | None,
        typer.Option("--cause", help="NAME=COUNT, repeatable; overrides the difficulty default."),
    ] = None,
    config_dir: Annotated[Path, typer.Option("--config-dir")] = Path("config"),
) -> None:
    """Generate one business date of reconciliation data plus labels.json."""
    try:
        day = date.fromisoformat(business_date)
    except ValueError as exc:
        raise typer.BadParameter(f"not a date: {business_date!r}", param_hint="--date") from exc
    try:
        settings = load_settings(config_dir)
        counts = parse_causes(cause or [], settings.knobs_for(difficulty).default_cause_count)
        builder = Builder(settings, day, txns, seed, difficulty, counts)
        builder.build()
    except GenerationError as exc:
        raise typer.BadParameter(str(exc)) from exc
    write_day(builder, out)


if __name__ == "__main__":
    app()
