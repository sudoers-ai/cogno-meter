"""The code of ``docs/REPORTS.md``, taken from the document and run."""

import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from reports_world import BAKERY, NOW, ledger, reports_over

from cogno_meter.reports import (AskPolicy, ClosedView, CostQuestion, CostReports, TrailReports,
                                 answer_cost_question)

GUIDE = (Path(__file__).parents[2] / "docs" / "REPORTS.md").read_text(encoding="utf-8")
BLOCKS = re.findall(r"^```python\n(.*?)^```", GUIDE, re.S | re.M)


async def run(block, **given):
    """The block, inside a function, and what it calls ``answer``."""
    lines = "".join(f"    {line}\n" for line in block.splitlines())
    exec(f"async def block():\n{lines}    return answer\n", given)  # noqa: S102 - our own document
    return await given["block"]()


def test_the_first_example_runs_as_it_is(capsys):
    exec(compile(BLOCKS[0], "REPORTS.md", "exec"), {})              # noqa: S102 - our own document
    printed = capsys.readouterr().out
    assert "- coach: 1,000 tokens | R$ 0.1000\n" in printed and "'tokens': 1000" in printed


@pytest.mark.parametrize("room, first", [(False, "Not available: no one by that name"), (True, "Not available here")])
async def test_the_question(room, first):
    session = SimpleNamespace(tenant_id=BAKERY, role="owner", user_id="ivo", is_group=room)
    answer = await run(BLOCKS[1], reports=reports_over(await ledger()), session=session, message_text="",
                       CostQuestion=CostQuestion, answer_cost_question=answer_cost_question)
    assert answer.text.startswith(first)


async def test_the_trail():
    class Store:
        async def recent(self, tenant_id, *, limit, offset):
            return [SimpleNamespace(tenant_id=tenant_id, action="LOGIN", actor="rosa", target="", id=1,
                                    detail='{"outcome": "ok", "name": "Rosa"}', created_at=NOW)][offset:]

    answer = await run(BLOCKS[2], audit_store=Store(), ClosedView=ClosedView,
                       TrailReports=lambda *a, **k: TrailReports(*a, **k, clock=lambda: NOW))
    assert answer.text.splitlines()[1:] == ['- [LOGIN] Actor: contact - {"outcome": "ok"}']


def test_the_tables_name_every_option_that_loosens():
    for owner in (CostReports, AskPolicy):
        options = {name for name, p in inspect.signature(owner).parameters.items() if p.default is False}
        assert options and all(re.search(rf"^\| `{name}` \| `False` \|", GUIDE, re.M) for name in options)
