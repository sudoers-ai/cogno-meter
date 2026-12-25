"""``LOGGING.md`` lists every event of ``cogno_meter.guard``, with its level, and no other."""

import ast
import re
from pathlib import Path

import cogno_meter.guard

PACKAGE = Path(cogno_meter.guard.__file__).parent
ROOT = Path(__file__).resolve().parents[2]
LEVELS = {"debug": "DEBUG", "info": "INFO", "warning": "WARNING", "error": "ERROR"}


def _calls():
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"):
                yield path.name, node


def _in_code():
    found = {}
    for name, node in _calls():
        level = node.func.attr
        if level == "log":
            levels = {n.attr for n in ast.walk(node.args[0]) if isinstance(n, ast.Attribute)}
            text = node.args[1].value
        else:
            levels, text = {LEVELS[level]}, node.args[0].value
        event = re.match(r"event=([a-z_]+)( |$)", text)
        assert event, f"{name}: a line without its event: {text}"
        found.setdefault(event.group(1), set()).update(levels)
    return found


def _in_document():
    section = (ROOT / "LOGGING.md").read_text(encoding="utf-8").split("## The events of `guard/`")[1]
    section = section.split("\n## ")[0]
    rows = re.findall(r"^\| `([a-z_]+)` \| ([A-Z, ]+) \| .+ \|$", section, re.M)
    assert len(rows) == len(dict(rows))
    return {event: set(levels.split(", ")) for event, levels in rows}


def test_the_document_and_the_code_name_the_same_events_and_levels():
    assert _in_code() == _in_document()
    assert _in_document()


def test_no_line_carries_the_text_of_an_exception():
    for name, node in _calls():
        assert not any(k.arg == "exc_info" for k in node.keywords), name
        for arg in node.args[1:]:
            raw = [n.id for n in ast.walk(arg) if isinstance(n, ast.Name) and n.id in ("exc", "cause")]
            assert not raw or "type(exc).__name__" in ast.unparse(arg) or raw == ["cause"], name
