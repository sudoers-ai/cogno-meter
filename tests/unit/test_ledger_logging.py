"""LOGGING.md lists what the ledger logs: the same events, with the same fields, both ways."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _logged() -> "dict[str, tuple[str, frozenset[str]]]":
    """Each event a logger call of the sub-package writes: its level and its fields."""
    found = {}
    for path in sorted((ROOT / "cogno_meter" / "ledger").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in LEVELS and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "logger"):
                continue
            message = node.args[0]
            assert isinstance(message, ast.Constant), f"{path.name}:{node.lineno} is not lazy"
            name, *fields = re.findall(r"(\w+)=(%?\w+)", message.value)
            assert name[0] == "event", f"{path.name}:{node.lineno} names no event"
            assert name[1] not in found, f"{name[1]} is logged from two places"
            found[name[1]] = (node.func.attr, frozenset(key for key, _ in fields))
    return found


def _documented() -> "dict[str, frozenset[str]]":
    text = (ROOT / "LOGGING.md").read_text(encoding="utf-8")
    section = text.split("## The ledger (`cogno_meter.ledger`)", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")]
            for line in section.splitlines() if line.startswith("| `")]
    return {row[0].strip("`"): frozenset(re.findall(r"`(\w+)`", row[1])) for row in rows}


def test_every_event_is_listed_with_its_fields():
    logged = _logged()
    assert len(logged) >= 9
    assert {name: fields for name, (_, fields) in logged.items()} == _documented()


def test_the_ledger_warns_and_never_more():
    assert {level for level, _ in _logged().values()} == {"warning"}
