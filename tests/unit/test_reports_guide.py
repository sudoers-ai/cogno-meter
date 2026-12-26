"""The code of ``docs/REPORTS.md``, taken from the document and run."""

import inspect
import re
from pathlib import Path

from cogno_meter.reports import CostReports

GUIDE = (Path(__file__).parents[2] / "docs" / "REPORTS.md").read_text(encoding="utf-8")
BLOCKS = re.findall(r"^```python\n(.*?)^```", GUIDE, re.S | re.M)


def test_the_first_example_runs_as_it_is(capsys):
    exec(compile(BLOCKS[0], "REPORTS.md", "exec"), {})              # noqa: S102 - our own document
    printed = capsys.readouterr().out
    assert "- coach: 1,000 tokens | R$ 0.1000\n" in printed and "'tokens': 1000" in printed


def test_the_tables_name_every_option_that_loosens():
    options = {name for name, p in inspect.signature(CostReports).parameters.items() if p.default is False}
    assert options and all(re.search(rf"^\| `{name}` \| `False` \|", GUIDE, re.M) for name in options)
