"""LOGGING.md lists what the reports log: the same events, with the same fields, both ways."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _calls() -> "list[ast.Call]":
    return [node for path in sorted((ROOT / "cogno_meter" / "reports").glob("*.py"))
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in LEVELS and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"]


def _documented() -> "dict[str, frozenset[str]]":
    text = (ROOT / "LOGGING.md").read_text(encoding="utf-8")
    section = text.split("## The reports (`cogno_meter.reports`)", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")]
            for line in section.splitlines() if line.startswith("| `")]
    return {row[0].strip("`"): frozenset(re.findall(r"`(\w+)`", row[1])) for row in rows}


def test_every_event_is_listed_with_its_fields():
    logged = {}
    for call in _calls():
        message = call.args[0]
        assert isinstance(message, ast.Constant), f"line {call.lineno} is not lazy"
        name, *fields = re.findall(r"(\w+)=(%?\w+)", message.value)
        assert name[0] == "event" and name[1] not in logged
        logged[name[1]] = frozenset(key for key, _ in fields)
    assert len(logged) == 5
    assert logged == _documented()


def test_the_reports_warn_and_log_the_class_of_an_error_and_nothing_else_of_it():
    for call in _calls():
        assert call.func.attr == "warning" and not call.keywords
        for argument in call.args[1:]:
            assert ast.unparse(argument) in ("directory", "type(exc).__name__", "exc.error_class")
