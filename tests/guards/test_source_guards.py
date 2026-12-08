"""Build-breaking guards over src/recon.

Rule 1 (money is integer minor units) and rule 3 (the core engine stays pure)
are enforced here by scanning source, so a violation fails CI instead of a
reviewer having to notice it. Each guard is also run against planted bad code
to prove it can fail.
"""

from __future__ import annotations

import ast
import io
import itertools
import sys
import tokenize
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "recon"
MONEY = "money.py"

# Modules and packages that form the pure core (AGENTS.md rule 3).
CORE = ("engine", "rules", "breaks", "money", "clock")

# Anything that opens a socket, directly or as its purpose.
NETWORK_MODULES = frozenset(
    {
        "socket", "ssl", "http", "urllib", "smtplib", "ftplib", "imaplib", "poplib",
        "socketserver", "xmlrpc", "asyncio", "requests", "httpx", "aiohttp", "urllib3",
        "psycopg", "psycopg2", "sqlalchemy", "slack_bolt", "slack_sdk", "fastapi",
        "uvicorn", "openai", "anthropic", "groq", "ollama",
    }
)  # fmt: skip

# Inexact numeric modules: no money maths may route through them (DESIGN.md
# overrides AGENTS.md here: not even money.py may use Decimal).
INEXACT_MODULES = frozenset({"decimal", "fractions", "cmath", "statistics"})


def python_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def is_number(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, int | float)


def node_violation(node: ast.AST, *, is_money: bool) -> str | None:  # noqa: PLR0911 -- one return per rule
    if isinstance(node, ast.Constant) and isinstance(node.value, float | complex):
        return f"float literal {node.value!r}"
    if isinstance(node, ast.Name) and node.id == "float":
        return "use of float"
    if isinstance(node, ast.Import):
        bad = [a.name for a in node.names if a.name.split(".")[0] in INEXACT_MODULES]
        return f"import {', '.join(bad)}" if bad else None
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        top = node.module.split(".")[0]
        return f"from {node.module} import" if top in INEXACT_MODULES else None
    if isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(node.op, ast.Div):
        if is_money:
            return "true division in money.py"
        operands = (node.left, node.right) if isinstance(node, ast.BinOp) else (node.value,)
        if any(is_number(o) for o in operands):
            return "division by a number outside money.py"
    return None


def numeric_hygiene_violations(path: Path, *, is_money: bool) -> list[str]:
    source = path.read_text(encoding="utf-8")
    found: list[str] = []
    for node in ast.walk(ast.parse(source, filename=str(path))):
        problem = node_violation(node, is_money=is_money)
        if problem:
            found.append(f"{path.name}:{getattr(node, 'lineno', 0)}: {problem}")
    if not is_money:
        # Token scan, not text scan: "round(" in a comment or string is not a call.
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok, nxt in itertools.pairwise(tokens):
            if tok.type == tokenize.NAME and tok.string == "round" and nxt.string == "(":
                found.append(f"{path.name}:{tok.start[0]}: round( outside money.py")
    return found


def module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def is_core(module: str) -> bool:
    parts = module.split(".")
    return len(parts) >= 2 and parts[0] == "recon" and parts[1] in CORE


def imported_modules(path: Path, root: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = module_name(path, root)
    if path.name != "__init__.py":
        package = package.rpartition(".")[0]
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)]
                target = ".".join([*base, node.module] if node.module else base)
            else:
                target = node.module or ""
            out.append((node.lineno, target))
            # "from recon import slack" imports a submodule, not a name.
            out.extend((node.lineno, f"{target}.{alias.name}") for alias in node.names)
    return out


def purity_violations(root: Path) -> list[str]:
    found: list[str] = []
    for path in python_files(root):
        module = module_name(path, root)
        if not is_core(module):
            continue
        for line, target in imported_modules(path, root):
            top = target.split(".")[0]
            if top == "recon" and target != "recon" and not is_core(target):
                # Allow "from recon.money import RoundMode": the name check below
                # sees "recon.money.RoundMode", whose prefix is core.
                prefix = ".".join(target.split(".")[:2])
                if not is_core(prefix):
                    found.append(f"{module}:{line}: core imports non-core {target}")
            elif top in NETWORK_MODULES:
                found.append(f"{module}:{line}: core imports network module {target}")
    return found


# --- the guards, run against the real source tree --------------------------


def test_src_exists() -> None:
    assert (SRC / MONEY).is_file()


@pytest.mark.parametrize("path", python_files(SRC), ids=lambda p: p.name)
def test_numeric_hygiene(path: Path) -> None:
    assert numeric_hygiene_violations(path, is_money=path.name == MONEY) == []


def test_core_is_pure() -> None:
    assert purity_violations(SRC) == []


def test_network_list_names_real_stdlib_modules() -> None:
    # Catch typos in the deny-list for the stdlib part of it.
    for name in ("socket", "ssl", "http", "urllib", "asyncio"):
        assert name in sys.stdlib_module_names


# --- the guards can fail ---------------------------------------------------


@pytest.mark.parametrize(
    ("code", "is_money", "needle"),
    [
        ("FEE = 0.02\n", False, "float literal"),
        ("FEE = 2e-2\n", True, "float literal"),
        ("x = float('1')\n", True, "use of float"),
        ("from decimal import Decimal\n", True, "from decimal"),
        ("import fractions\n", False, "import fractions"),
        ("y = round(3)\n", False, "round("),
        ("y = x.round(2)\n", False, "round("),
        ("y = a / 100\n", False, "division by a number"),
        ("y = a / b\n", True, "true division in money.py"),
        ("a /= 2\n", True, "true division in money.py"),
    ],
)
def test_numeric_guard_catches(tmp_path: Path, code: str, is_money: bool, needle: str) -> None:
    path = tmp_path / (MONEY if is_money else "other.py")
    path.write_text(code, encoding="utf-8")
    assert any(needle in v for v in numeric_hygiene_violations(path, is_money=is_money))


@pytest.mark.parametrize(
    "code",
    ["y = round(3)\n", "p = base / 'x'\n", "y = a // 100\n", "# round(x) in a comment\n"],
)
def test_numeric_guard_allows(tmp_path: Path, code: str) -> None:
    # round( is allowed in money.py; path joins and floor division are fine anywhere;
    # comments are not code.
    is_money = code.startswith("y = round")
    path = tmp_path / (MONEY if is_money else "other.py")
    path.write_text(code, encoding="utf-8")
    assert numeric_hygiene_violations(path, is_money=is_money) == []


@pytest.mark.parametrize(
    ("relpath", "code", "needle"),
    [
        ("engine/cascade.py", "from recon.slack import cards\n", "non-core recon.slack"),
        ("engine/cascade.py", "from recon import agent\n", "non-core recon.agent"),
        ("rules/loader.py", "import recon.api.routes\n", "non-core recon.api"),
        ("breaks/classify.py", "from ..db import session\n", "non-core recon.db"),
        ("money.py", "import socket\n", "network module socket"),
        ("clock.py", "import urllib.request\n", "network module urllib"),
        ("engine/__init__.py", "from sqlalchemy import select\n", "network module sqlalchemy"),
    ],
)
def test_purity_guard_catches(tmp_path: Path, relpath: str, code: str, needle: str) -> None:
    root = tmp_path / "recon"
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")
    assert any(needle in v for v in purity_violations(root))


@pytest.mark.parametrize(
    ("relpath", "code"),
    [
        ("engine/cascade.py", "from recon.money import RoundMode, apply_bps\n"),
        ("engine/cascade.py", "from ..rules import fees\n"),
        ("breaks/classify.py", "from recon import money, clock\n"),
        ("slack/cards.py", "from recon.agent import contract\nimport httpx\n"),  # not core
        ("money.py", "from enum import StrEnum\nimport re\n"),
    ],
)
def test_purity_guard_allows(tmp_path: Path, relpath: str, code: str) -> None:
    root = tmp_path / "recon"
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")
    assert purity_violations(root) == []
