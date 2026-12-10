"""The ``recon`` command line: a thin layer over recon.run, with no logic of its own.

``python -m recon.cli`` runs the same thing as the ``recon`` script.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Annotated, NoReturn

import typer
import yaml
from pydantic import ValidationError
from rich import box
from rich.console import Console
from rich.table import Table
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from recon.adapters.mapping import MappingError, SourceMapping, load_currencies, load_mapping
from recon.agent.cache import CacheError, ResponseCache
from recon.agent.config import load_agent_config, load_policy
from recon.agent.providers import make_provider
from recon.audit.verify import run_verifier
from recon.clock import format_date, parse_date
from recon.db.schema_version import SchemaOutOfDateError, assert_schema_current
from recon.db.session import make_engine
from recon.engine.summary import MatchSummary
from recon.money import format_amount, format_percent
from recon.rules.loader import RuleError
from recon.run.ingest import IngestResult, Outcome, ingest_file
from recon.run.match import NothingIngestedError, RunInProgressError, run_matching
from recon.run.rules import load_published_rules
from recon.run.triage import Result
from recon.run.triage import triage as run_triage

# The driver otherwise waits over two minutes for a database that is not running.
# A connect_timeout in DATABASE_URL takes precedence.
CONNECT_TIMEOUT_SECONDS = 10

app = typer.Typer(add_completion=False, no_args_is_help=True)


@app.callback()
def recon() -> None:
    """Three-way ledger reconciliation."""
    # Without a callback, Typer drops the name of an app's only command, and
    # `recon ingest DIR` would read "ingest" as the directory.


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


def _load_sources(config_dir: Path) -> list[tuple[str, SourceMapping]]:
    path = config_dir / "ingest.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not document:
        raise MappingError(f"{path}: expected CSV file names mapped to mapping files")
    return [
        (str(name), load_mapping(config_dir / str(mapping))) for name, mapping in document.items()
    ]


def _engine() -> Engine:
    return make_engine(connect_timeout=CONNECT_TIMEOUT_SECONDS)


def _summary(day: date, results: Sequence[tuple[str, IngestResult]]) -> Table:
    # No side borders, so every column fits an 80-column terminal.
    table = Table(
        title=f"Ingest for {format_date(day)}",
        box=box.SIMPLE_HEAD,
        show_edge=False,
        padding=(0, 1, 0, 0),
    )
    table.add_column("File", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    for heading in ("Parsed", "Quarantined", "Inserted", "Updated"):
        table.add_column(heading, justify="right", no_wrap=True)
    table.add_column("Repeat", no_wrap=True)
    for name, result in results:
        repeat = "yes" if result.outcome is Outcome.DUPLICATE else "no"
        table.add_row(
            name,
            result.outcome.value,
            # Every row that was not quarantined became exactly one record.
            str(result.inserted + result.updated),
            str(result.quarantined),
            str(result.inserted),
            str(result.updated),
            repeat,
        )
    return table


@app.command()
def ingest(
    directory: Annotated[
        Path,
        typer.Argument(
            metavar="DIR", exists=True, file_okay=False, help="Directory holding the day's CSVs."
        ),
    ],
    business_date: Annotated[str, typer.Option("--date", help="Business date, YYYY-MM-DD.")],
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Where ingest.yaml and the mappings live.")
    ] = Path("config"),
) -> None:
    """Ingest the CSVs in DIR and report what happened to each.

    Exits 1 if any file failed. Quarantined rows and repeated files are not
    failures.
    """
    try:
        day = parse_date(business_date)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--date") from exc

    # Everything that can be checked is checked before the first file is ingested.
    try:
        sources = _load_sources(config_dir)
        currencies = load_currencies(config_dir / "currencies.yaml")
        missing = [name for name, _ in sources if not (directory / name).is_file()]
        if missing:
            _fail(f"not found in {directory}: {', '.join(missing)}. Nothing was ingested.")
        engine = _engine()
    except (OSError, yaml.YAMLError, MappingError, RuntimeError, SQLAlchemyError) as exc:
        _fail(str(exc))

    results: list[tuple[str, IngestResult]] = []
    error = None
    try:
        for name, mapping in sources:
            try:
                result = ingest_file(engine, directory / name, mapping, currencies, day)
            except (OSError, SQLAlchemyError) as exc:
                # The driver's message, without SQLAlchemy's SQL and parameter dump.
                cause = getattr(exc, "orig", None) or exc
                error = f"{name}: {str(cause).strip()}"
                break
            results.append((name, result))
    finally:
        engine.dispose()

    if results:
        Console().print(_summary(day, results))
    for name, result in results:
        if result.outcome in (Outcome.FAILED, Outcome.DUPLICATE):
            typer.echo(result.message)
        elif result.quarantined:
            typer.echo(f"{name}: see quarantined_row where file_id = {result.file_id}")
    if error:
        _fail(error)
    if any(result.outcome is Outcome.FAILED for _, result in results):
        raise typer.Exit(1)


def _table(title: str | None = None, *, show_header: bool = True) -> Table:
    # No side borders, so every column fits an 80-column terminal.
    return Table(
        title=title,
        box=box.SIMPLE_HEAD,
        show_edge=False,
        show_header=show_header,
        padding=(0, 1, 0, 0),
    )


def _stage_table(day: date, summary: MatchSummary) -> Table:
    table = _table(f"Match for {format_date(day)}")
    table.add_column("Leg", no_wrap=True)
    table.add_column("Stage", no_wrap=True)
    table.add_column("Groups", justify="right", no_wrap=True)
    table.add_column("Records matched", justify="right", no_wrap=True)
    for stage in summary.stages:
        table.add_row(stage.leg.value, stage.stage.value, f"{stage.groups:,}", f"{stage.records:,}")
    return table


def _totals_table(summary: MatchSummary, scales: Mapping[str, int]) -> Table:
    table = _table(show_header=False)
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_row("Records matched", f"{summary.records_matched:,}")
    table.add_row("Records unmatched", f"{summary.records_unmatched:,}")
    rate = summary.rate_by_count_bps
    table.add_row(
        "Match rate by count",
        "n/a: no ledger rows"
        if rate is None
        else f"{format_percent(rate)} of ledger rows "
        f"({summary.ledger_matched:,} of {summary.ledger_rows:,})",
    )
    label = "Match rate by value"
    for value in summary.ledger_value:
        scale = scales[value.currency]
        by_value = value.rate_bps
        table.add_row(
            label,
            f"n/a: no {value.currency} value"
            if by_value is None
            else f"{format_percent(by_value)} of ledger {value.currency} "
            f"({format_amount(value.matched_minor, scale)} of "
            f"{format_amount(value.total_minor, scale)})",
        )
        label = ""  # one line per currency under a single label
    if not summary.ledger_value:
        table.add_row(label, "n/a: no ledger rows")
    return table


@app.command()
def match(
    business_date: Annotated[str, typer.Option("--date", help="Business date, YYYY-MM-DD.")],
    rules_file: Annotated[
        Path, typer.Option("--rules", help="Rule file, relative to --config-dir.")
    ] = Path("gateways/razorpay.yaml"),
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Where the rule files and currencies live.")
    ] = Path("config"),
) -> None:
    """Run the matching cascade over the data ingested for a date and summarise it.

    Matching the same files under the same rules again is a no-op that prints
    the stored summary. Match rates are over ledger rows, by count and by value.
    """
    try:
        day = parse_date(business_date)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--date") from exc

    try:
        scales = load_currencies(config_dir / "currencies.yaml")
        engine = _engine()
    except (OSError, yaml.YAMLError, MappingError, RuntimeError, SQLAlchemyError) as exc:
        _fail(str(exc))
    try:
        assert_schema_current(engine)  # before the rule set is published, too
        rules = load_published_rules(engine, config_dir / rules_file, config_dir)
        result = run_matching(engine, day, rules)
    except (RuleError, NothingIngestedError, RunInProgressError, SchemaOutOfDateError) as exc:
        _fail(str(exc))
    except (OSError, SQLAlchemyError) as exc:
        # The driver's message, without SQLAlchemy's SQL and parameter dump.
        _fail(str(getattr(exc, "orig", None) or exc).strip())
    finally:
        engine.dispose()

    console = Console()
    console.print(_stage_table(day, result.summary))
    console.print(_totals_table(result.summary, scales))
    typer.echo(result.message)


@app.command()
def triage(
    rules_file: Annotated[
        Path, typer.Option("--rules", help="Rule file, relative to --config-dir.")
    ] = Path("gateways/razorpay.yaml"),
    config_dir: Annotated[
        Path, typer.Option("--config-dir", help="Where agent.yaml and policy.yaml live.")
    ] = Path("config"),
) -> None:
    """Ask the model about every open break the classifier left UNCLASSIFIED.

    A validated answer becomes a proposal for a human to approve; two rejected
    answers escalate the break. A provider that cannot be reached (no API key,
    no network) changes nothing, and the break waits for the next attempt.
    Answers come from the response cache first, so asking again costs nothing.
    """
    try:
        agent = load_agent_config(config_dir / "agent.yaml")
        policy = load_policy(config_dir / "policy.yaml")
        scales = load_currencies(config_dir / "currencies.yaml")
        engine = _engine()
    except (OSError, yaml.YAMLError, ValidationError, MappingError, SQLAlchemyError) as exc:
        _fail(str(exc))
    cache = ResponseCache(config_dir.parent / agent.cache_dir)
    try:
        assert_schema_current(engine)
        rules = load_published_rules(engine, config_dir / rules_file, config_dir)
        outcomes = run_triage(
            engine,
            provider=make_provider(agent.selected),
            cache=cache,
            policy=policy,
            rules=rules,
            scales=scales,
        )
    except (RuleError, SchemaOutOfDateError, CacheError) as exc:
        _fail(str(exc))
    except (OSError, SQLAlchemyError) as exc:
        _fail(str(getattr(exc, "orig", None) or exc).strip())
    finally:
        engine.dispose()

    table = _table(f"Triage with {agent.selected.model}")
    for name in ("break", "outcome", "detail"):
        table.add_column(name, overflow="fold")
    for outcome in outcomes:
        table.add_row(outcome.fingerprint[:12], outcome.result.value, outcome.detail)
    Console().print(table)
    typer.echo(f"{len(outcomes)} break(s) considered")
    if any(o.result is Result.UNAVAILABLE for o in outcomes):
        raise typer.Exit(1)


@app.command("verify-audit")
def verify_audit() -> None:
    """Walk the audit chain from the genesis event and recompute every hash.

    Prints how many events verified. At the first event that fails, prints its
    sequence number and what was expected against what was found. Exits 0 if the
    chain is intact, 1 if it is broken, and 2 if it could not be checked.
    """
    status = run_verifier()
    if status:
        raise typer.Exit(status)


if __name__ == "__main__":
    app()
