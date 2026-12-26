"""The code that ``docs/GUARD.md`` asks a deployment to write, taken from the document and run."""

import random
import re
from pathlib import Path

from guard_catalogue import CATALOGUE, subscription
from test_guard_overage import World, biller

GUIDE = (Path(__file__).parents[2] / "docs" / "GUARD.md").read_text(encoding="utf-8")


def code(name, **given):
    """What the document's block that defines ``name`` leaves behind, over the stores it is given."""
    block, = [found for found in re.findall(r"^```python\n(.*?)^```", GUIDE, re.S | re.M)
              if f"def {name}(" in found]
    exec(block, given)                                              # noqa: S102 - our own document
    return given


class Table:
    """``get`` and ``put`` over a dict, as the document asks of the two stores."""

    def __init__(self):
        self.rows = {}

    async def get(self, *key):
        return self.rows.get(key)

    async def put(self, tenant_id, terms):
        self.rows[(tenant_id, terms.period)] = terms


async def test_every_closed_month_is_charged_when_the_terms_are_written_every_month():
    """150 tenants for a year, one contract in ten changed each month. Written only when something
    changed, most months have no terms: listed on every run, and charged on none."""
    rng = random.Random(7)
    months = [f"2031-{m:02d}" for m in range(1, 13)]
    contracts, every_month, on_change = Table(), Table(), Table()
    tenants, owed = [f"t{i}" for i in range(150)], {}
    guide = {store: code("write_terms", subscriptions=contracts, terms=store, catalogue=CATALOGUE)
             for store in (every_month, on_change)}
    for month in months:
        changed = [t for t in tenants if month == "2031-01" or rng.random() < 0.1]
        for t in changed:
            contracts.rows[(t,)] = subscription(rng.choice(["seed", "grove", "canopy"]))
        await guide[every_month]["write_terms"](tenants, month)
        await guide[on_change]["write_terms"](changed, month)
        for t in tenants:
            plan = CATALOGUE.get(contracts.rows[(t,)].plan_id)
            owed[(t, month)] = max(0, 9_000_000 - plan.monthly_token_limit) * plan.overage_price / 10**6

    async def year(store):
        """Billed after the year is over, when the subscriptions hold only the last contract."""
        world, missing, total = World(9_000_000), 0, 0.0
        for month in months:
            out = await biller(world, contracts, terms_of=guide[store]["terms_of_period"],
                               closed_period=lambda: "2031-12").bill_all(tenants, period=month)
            missing, total = missing + len(out.get("terms_unavailable", ())), total + out["total"]
        return missing, round(total, 2)
    assert await year(every_month) == (0, round(sum(owed.values()), 2))
    missing, charged = await year(on_change)
    assert missing > 1_400 and charged < sum(owed.values()) / 5


def test_the_document_says_every_month_and_not_only_on_a_change():
    said = " ".join(GUIDE.split())
    assert "EVERY month, for every tenant that has a subscription" in said
