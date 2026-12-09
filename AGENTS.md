# Ledger Reconciliation & Break-Resolution Agent

A daily three-way reconciliation engine: internal ledger vs payment-gateway
settlement vs bank statement. Unmatched amounts become "breaks" that get
explained, proposed, and approved by a human in Slack, with an audit trail.

## Read first

`docs/DESIGN.md` is the full spec: the break taxonomy, the matching cascade,
the data model, and the phase plan. Read it before writing any code. If this
file and DESIGN.md disagree, DESIGN.md wins.

## Hard rules

1. **Money is a signed int in minor units**, with a separate currency string.
   No `float`, no `double precision`, no `Decimal` arithmetic anywhere outside
   `money.py`. All amount maths goes through `money.py`.

2. **Rates, tolerances and windows live in `config/` only.** Never write a rate
   literal such as `0.02`, `200`, `0.18` or a day-count into `src/`. If you
   need a value, read it from the resolved rule set.

3. **The core engine stays pure.** `recon.engine`, `recon.rules`,
   `recon.breaks`, `recon.money` and `recon.clock` must not import
   `recon.slack`, `recon.api`, `recon.agent`, or anything that opens a socket.

4. **Tests before implementation** for anything arithmetic. Write the failing
   test, show it to me, then implement.

5. **The LLM never computes a number.** It explains and classifies only, and
   its output is validated against the engine's own evidence.

6. **Determinism.** Iterate candidates in a total order by natural key, never
   in dict or database order. Same inputs plus same rule version must give
   identical output.

7. Never annotate a canonical record as `object`. Use the record union
   (LedgerRecord | GatewayRecord | PayoutRecord | BankRecord) or a Protocol
   that declares the fields you read.

## Commands

```
docker compose up -d           # start Postgres
uv run python -m pytest        # tests
uv run ruff check .            # lint
uv run python -m mypy src      # types
uv run python -m alembic upgrade head   # migrations
```

All three of pytest, ruff and mypy must pass before you say a task is done.

## Conventions

- Record identity is the natural key `(source_type, source_system, external_id)`,
  never the database primary key, never `(file_id, row_number)`.
- Schema changes go in an Alembic migration. Never edit a migration that is
  already committed.
- Read CSVs with every column as a string, then convert explicitly. Never let
  an id column be inferred as a number.
- Secrets go in `.env`, which is gitignored. Never put a token in code, a test,
  or a commit.
- Postgres runs on host port 5433, not 5432, because 5432 is taken by another
  project on this machine. Never change it back.

## Do not

- Do not add a queue, cache, vector store or second database. Postgres holds
  everything.
- Do not post to a real general ledger. Journal entries stay as proposals.
- Do not commit real bank or gateway data. Use `tools/gen_synthetic.py`.
- Do not widen a tolerance to make a test pass. A failing match is information.

## Current phase

Phase 6, breaks, classification and lifecycle. Scope and exit criteria are in the phase plan in
`docs/DESIGN.md`. Do not start the next phase until this one's tests pass.