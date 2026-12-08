"""Read a CSV into string records, each with its line number and raw text.

Polars does the reading, with every column as a string. It reports neither line
numbers nor raw text, and one malformed row can fail or silently truncate a whole
file, so records are framed and checked here first and only well-formed ones are
handed to Polars.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

import polars as pl


class CsvError(ValueError):
    """The file as a whole cannot be read."""


@dataclass(frozen=True)
class Record:
    line_no: int  # 1-based physical line on which the record starts
    raw: str
    values: dict[str, str]


@dataclass(frozen=True)
class BadRecord:
    line_no: int
    raw: str
    reason: str


@dataclass(frozen=True)
class CsvContent:
    header: tuple[str, ...]
    records: tuple[Record, ...]
    bad: tuple[BadRecord, ...]


def _storable(raw: str) -> str:
    """Make raw text safe for a Postgres text column: valid UTF-8 and no NUL."""
    clean = raw.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return clean.replace("\x00", "�")


def _split_fields(raw: str) -> list[str] | None:
    """The fields of exactly one CSV record, or None if ``raw`` is not one."""
    try:
        rows = list(csv.reader(io.StringIO(raw, newline=""), strict=True))
    except csv.Error:
        return None
    return rows[0] if len(rows) == 1 else None


def _problem(raw: str, fields: list[str] | None, width: int) -> str | None:
    if "\x00" in raw:
        return "contains a NUL byte"
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return "not valid UTF-8"
    if fields is None:
        return "malformed quoting"
    if len(fields) != width:
        return f"expected {width} fields, found {len(fields)}"
    return None


def _frame(lines: list[str], start: int) -> tuple[str, int]:
    """The record starting at ``start`` and the index just past it.

    A record continues onto the next line while it holds an odd number of quotes.
    """
    end = start + 1
    quotes = lines[start].count('"')
    while quotes % 2 and end < len(lines):
        quotes += lines[end].count('"')
        end += 1
    return "\n".join(lines[start:end]).removesuffix("\r"), end


def read_csv(data: bytes) -> CsvContent:
    lines = data.decode("utf-8-sig", errors="surrogateescape").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise CsvError("the file is empty")

    header_raw, index = _frame(lines, 0)
    header = _split_fields(header_raw)
    if header is None or _problem(header_raw, header, len(header)):
        raise CsvError("the header row cannot be read")
    repeated = sorted({name for name in header if header.count(name) > 1})
    if repeated:
        raise CsvError(f"the header repeats column(s): {', '.join(repeated)}")

    accepted: list[tuple[int, str]] = []
    bad: list[BadRecord] = []
    while index < len(lines):
        if not lines[index].strip():
            index += 1
            continue
        raw, end = _frame(lines, index)
        problem = _problem(raw, _split_fields(raw), len(header))
        if problem is None:
            accepted.append((index + 1, raw))
        else:
            if end > index + 1:
                # A stray quote swallowed later lines: give up on this line only
                # and resynchronise on the next one.
                raw, end = lines[index].removesuffix("\r"), index + 1
                problem = "unbalanced quote"
            bad.append(BadRecord(index + 1, _storable(raw), problem))
        index = end

    return CsvContent(
        header=tuple(header),
        records=_read_values(header_raw, tuple(header), accepted),
        bad=tuple(bad),
    )


def _read_values(
    header_raw: str, header: tuple[str, ...], accepted: list[tuple[int, str]]
) -> tuple[Record, ...]:
    if not accepted:
        return ()
    payload = "\n".join([header_raw, *(raw for _, raw in accepted)]) + "\n"
    try:
        frame = pl.read_csv(
            io.BytesIO(payload.encode("utf-8")),
            infer_schema=False,  # every column is a string; ids are never numbers
            empty_string_is_null=False,
        )
    except pl.exceptions.PolarsError as exc:
        raise CsvError(f"Polars could not read the file: {exc}") from exc
    if frame.height != len(accepted) or tuple(frame.columns) != header:
        raise CsvError("record framing and Polars disagree about the rows in this file")
    return tuple(
        Record(line_no, raw, {name: value or "" for name, value in row.items()})
        for (line_no, raw), row in zip(accepted, frame.iter_rows(named=True), strict=True)
    )
