"""The column mapping schema: how one source format becomes canonical fields.

A new bank or gateway format is a new YAML file, not new code. A mapping is
validated against the table it feeds when it is loaded, so a missing or
mistyped field fails before any file is read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import CHAR, Date, DateTime, Integer
from sqlalchemy.sql.elements import KeyedColumnElement

from recon.db.models import CANONICAL_MODELS
from recon.money import format_amount

SourceType = Literal["ledger", "gateway_txn", "gateway_payout", "bank"]
FieldType = Literal[
    "id", "string", "enum", "currency", "money", "scaled", "integer", "timestamp", "date"
]

# Columns ingest fills itself; a mapping may not target them.
BOOKKEEPING = frozenset({"id", "natural_key", "raw", "first_file_id", "last_file_id", "revision"})


class MappingError(ValueError):
    """A mapping or currency file that cannot be used; the message names the key."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OutflowWhen(_Strict):
    """Sign the amount as money out when ``column`` holds one of ``values``."""

    column: str
    values: tuple[str, ...] = Field(min_length=1)


class DebitCredit(_Strict):
    """Two unsigned statement columns that together make one signed amount."""

    debit: str
    credit: str


class FieldSpec(_Strict):
    target: str
    type: FieldType
    column: str | None = None
    constant: str | None = None
    required: bool = False
    currency_field: str | None = None  # money: which currency target sets the scale
    outflow_when: OutflowWhen | None = None  # money
    debit_credit: DebitCredit | None = None  # money
    scale: int | None = None  # scaled
    allowed: tuple[str, ...] | None = None  # enum
    strip_prefixes: tuple[str, ...] = ()  # id
    tz: str | None = None  # timestamp: a fixed source zone...
    tz_column: str | None = None  # ...or the column that names it
    format: str | None = None  # timestamp and date: strptime format; ISO when absent

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        sources = [self.column, self.constant, self.debit_credit]
        if sum(source is not None for source in sources) != 1:
            raise ValueError("give exactly one of column, constant or debit_credit")
        only_for = {
            "money": ("currency_field", "outflow_when", "debit_credit"),
            "scaled": ("scale",),
            "enum": ("allowed",),
            "id": ("strip_prefixes",),
            "timestamp": ("tz", "tz_column"),
        }
        for field_type, options in only_for.items():
            for option in options:
                if self.type != field_type and getattr(self, option):
                    raise ValueError(f"{option} applies only to type {field_type}")
        if self.format is not None and self.type not in {"timestamp", "date"}:
            raise ValueError("format applies only to types timestamp and date")
        if self.type == "money" and not self.currency_field:
            raise ValueError("money needs currency_field")
        if self.type == "scaled":
            if self.scale is None:
                raise ValueError("scaled needs scale")
            format_amount(0, self.scale)  # refuses a scale that is not a power of ten
        if self.type == "enum" and not self.allowed:
            raise ValueError("enum needs allowed")
        if self.type == "timestamp":
            if (self.tz is None) == (self.tz_column is None):
                raise ValueError("timestamp needs exactly one of tz or tz_column")
            if self.format is not None and not ("%H" in self.format or "%I" in self.format):
                raise ValueError("a timestamp format must read a time of day")
        return self

    def source_columns(self) -> tuple[str, ...]:
        """Every source column this field reads."""
        names = [self.column, self.tz_column]
        if self.outflow_when:
            names.append(self.outflow_when.column)
        if self.debit_credit:
            names.extend((self.debit_credit.debit, self.debit_credit.credit))
        return tuple(name for name in names if name is not None)


def _types_for(column: KeyedColumnElement[Any]) -> frozenset[str]:  # noqa: PLR0911
    """Which mapping types may feed a table column."""
    if column.name.endswith("_minor"):
        return frozenset({"money"})
    if column.name.endswith("_bps"):
        return frozenset({"scaled"})
    if isinstance(column.type, DateTime):
        return frozenset({"timestamp"})
    if isinstance(column.type, Date):
        return frozenset({"date"})
    if isinstance(column.type, Integer):
        return frozenset({"integer"})
    if isinstance(column.type, CHAR):
        return frozenset({"currency"})
    return frozenset({"id", "string", "enum"})


class SourceMapping(_Strict):
    source_type: SourceType
    source_system: str = Field(min_length=1)
    natural_key: tuple[str, ...] = Field(min_length=1)  # source columns, read as ids
    fields: tuple[FieldSpec, ...]

    @model_validator(mode="after")
    def _covers_the_table(self) -> Self:
        table = CANONICAL_MODELS[self.source_type].__table__
        columns = {c.name: c for c in table.columns if c.name not in BOOKKEEPING}
        specs: dict[str, FieldSpec] = {}
        for spec in self.fields:
            if spec.target in specs:
                raise ValueError(f"target {spec.target!r} is mapped twice")
            if spec.target not in columns:
                raise ValueError(f"target {spec.target!r} is not a column of {table.description}")
            if spec.type not in _types_for(columns[spec.target]):
                allowed = " or ".join(sorted(_types_for(columns[spec.target])))
                raise ValueError(f"target {spec.target!r} needs type {allowed}, not {spec.type}")
            specs[spec.target] = spec
        for name, column in columns.items():
            if not column.nullable and (name not in specs or not specs[name].required):
                raise ValueError(f"required field {name!r} must be mapped with required: true")
        for spec in self.fields:
            if spec.currency_field is None:
                continue
            currency = specs.get(spec.currency_field)
            if currency is None or currency.type != "currency" or not currency.required:
                raise ValueError(
                    f"{spec.target!r}: currency_field {spec.currency_field!r} "
                    "must name a required currency field"
                )
        return self

    def required_columns(self) -> tuple[str, ...]:
        """Source columns a file must have. Order follows the mapping, without repeats."""
        names: list[str] = list(self.natural_key)
        for spec in self.fields:
            if spec.required:
                names.extend(spec.source_columns())
            else:
                # A sign rule that silently did not apply would flip money, and a
                # missing zone column would drop timestamps: both fail the file.
                if spec.outflow_when:
                    names.append(spec.outflow_when.column)
                if spec.debit_credit:
                    names.extend((spec.debit_credit.debit, spec.debit_credit.credit))
        return tuple(dict.fromkeys(names))


def _read_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise MappingError(f"{path}: not valid YAML: {exc}") from exc


def load_mapping(path: Path) -> SourceMapping:
    try:
        return SourceMapping.model_validate(_read_yaml(path))
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'mapping'}: {error['msg']}"
            for error in exc.errors()
        )
        raise MappingError(f"{path}: {problems}") from exc


def load_currencies(path: Path) -> dict[str, int]:
    """Minor units per major unit, by currency code."""
    document = _read_yaml(path)
    if not isinstance(document, dict) or not document:
        raise MappingError(f"{path}: expected a mapping of currency code to minor_unit_scale")
    for code, scale in document.items():
        if not (isinstance(code, str) and len(code) == 3 and code.isupper()):
            raise MappingError(f"{path}: {code!r} is not a currency code")
        if type(scale) is not int:
            raise MappingError(f"{path}: {code}: expected an integer scale, got {scale!r}")
        try:
            format_amount(0, scale)
        except ValueError as exc:
            raise MappingError(f"{path}: {code}: {exc}") from exc
    return dict(document)
