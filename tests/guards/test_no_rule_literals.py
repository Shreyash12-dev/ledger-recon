"""No rate, tolerance or window may be written into src/recon (AGENTS.md rule 2).

Two checks, because neither alone is enough:

* a distinctive number from a rule file (200, 1800, 150000, ...) must not appear
  as a literal at all, and
* no literal may be bound to a name ending ``_bps``, ``_minor`` or ``_days``,
  which also catches the small values (2 days) the first check has to let by.

rules/schema.py is exempt, as the one place a default could legitimately live.
"""

import ast
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "recon"
EXEMPT = {SRC / "rules" / "schema.py"}
SUFFIXES = ("_bps", "_minor", "_days")
# Below this a number says nothing: 0 to 3 occur in any program.
SMALLEST_DISTINCTIVE = 4


def rule_values(node: object) -> set[int]:
    if isinstance(node, dict):
        return set().union(*(rule_values(v) for v in node.values())) if node else set()
    if isinstance(node, list):
        return set().union(*(rule_values(v) for v in node)) if node else set()
    if type(node) is int and node >= SMALLEST_DISTINCTIVE:
        return {node}
    return set()


def configured_values() -> set[int]:
    values: set[int] = set()
    for path in sorted((REPO / "config" / "gateways").glob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        document.pop("rule_set")  # id, version and minor_unit_scale are not rates
        values |= rule_values(document)
    return values


def literal_int(node: ast.expr | None) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def bindings(node: ast.AST) -> list[tuple[str, ast.expr | None]]:
    """(name, value) pairs introduced by an assignment, argument or dict entry."""
    if isinstance(node, ast.Assign):
        return [(t.id, node.value) for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [(node.target.id, node.value)]
    if isinstance(node, ast.keyword) and node.arg:
        return [(node.arg, node.value)]
    if isinstance(node, ast.Dict):
        return [
            (key.value, value)
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        ]
    if isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        defaulted = positional[len(positional) - len(node.defaults) :]
        pairs = list(zip(defaulted, node.defaults, strict=True))
        pairs += [(a, d) for a, d in zip(node.kwonlyargs, node.kw_defaults, strict=True) if d]
        return [(argument.arg, default) for argument, default in pairs]
    return []


def violations(source: str, values: set[int]) -> list[str]:
    tree = ast.parse(source)
    # SQLAlchemy's column ordering hint is layout, not a value.
    layout = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "sort_order"
    }
    found = []
    for node in ast.walk(tree):
        number = literal_int(node) if isinstance(node, ast.expr) else None
        if number in values and id(node) not in layout:
            found.append(f"line {node.lineno}: rule value {number}")
        for name, value in bindings(node):
            bound = literal_int(value)
            if name.lower().endswith(SUFFIXES) and bound not in (None, 0):
                found.append(f"{name} = {bound}")
    return found


def test_the_rule_files_give_the_guard_something_to_look_for() -> None:
    assert {200, 350, 1800, 150000} <= configured_values()


@pytest.mark.parametrize(
    "path",
    [p for p in sorted(SRC.rglob("*.py")) if p not in EXEMPT],
    ids=lambda p: p.relative_to(SRC).as_posix(),
)
def test_no_rule_literals(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8"), configured_values()) == []


@pytest.mark.parametrize(
    "code",
    [
        "fee = gross * 200\n",
        "if residual > 500: pass\n",
        "lag_days = 2\n",
        "def f(tax_bps=1): pass\n",
        "def f(*, window_days: int = 3): pass\n",
        "shift(cutoff_days=1)\n",
        "limits = {'amount_minor': 2}\n",
        "FEE_BPS: int = 7\n",
    ],
)
def test_the_guard_catches(code: str) -> None:
    assert violations(code, configured_values())


@pytest.mark.parametrize(
    "code",
    [
        "column(sort_order=100)\n",
        "total_minor = 0\n",
        "pairs = x[2]\n",
        "step = timedelta(days=1)\n",
    ],
)
def test_the_guard_allows(code: str) -> None:
    assert violations(code, configured_values()) == []
