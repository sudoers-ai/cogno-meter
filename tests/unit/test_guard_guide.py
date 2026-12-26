"""The code that ``docs/GUARD.md`` asks a deployment to write, taken from the document and run."""

import random
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from guard_catalogue import CATALOGUE, SEED, Store, plan, subscription, tenant
from test_guard_overage import World, biller

from cogno_meter import BudgetReason, PriceBook
from cogno_meter.guard import (BudgetGuard, GuardPolicy, OnFailure, OverageBiller, OverageStatus,
                               PeriodTerms, PlanCatalogue, QuotaExceededError, UnverifiedReason)
from cogno_meter.ledger import (InMemoryUsageEventStore, InMemoryUsageStore, LedgerRules,
                                LedgerWriteError, Meter)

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


# ── over the library's own ledger, as docs/HOST_INTEGRATION.md wires it ───────────────────────
BOOK = PriceBook.from_mapping({"llm": {"cloud:big": {"input": 1.0, "output": 1.0}}})


def ledger(catalogue):
    """A gate over a real :class:`Meter`: every million tokens costs 1.00."""
    totals, rules = InMemoryUsageStore(), LedgerRules(unstamped_rate=1.0)
    fine = InMemoryUsageEventStore(rules)
    meter = Meter(totals, events=fine, rules=rules, book=BOOK, embedding_model="local:vec",
                  fallback_rate=1.0, period_fn=lambda: "2031-04")
    guard = BudgetGuard(tenants=Store(tenant()), subscriptions=Store(subscription("seed")),
                        identities=Store(None), events=meter, usage=totals, catalogue=catalogue,
                        policy=GuardPolicy(on_ledger_failure=OnFailure.ALLOW),
                        plan_id_of=lambda sub: sub.plan_id, is_expired=lambda sub: False,
                        period=lambda: "2031-04")
    return guard, meter, fine


async def spend(meter, tokens, run):
    call = SimpleNamespace(stage="answer", model="cloud:big", tokens_in=tokens, tokens_out=0,
                           embedding_tokens=0)
    await meter.record_turn("acme", SimpleNamespace(stage_metrics=[call]), usage_id=run)


async def test_the_gate_reads_the_ledger_and_refuses_while_a_row_is_missing():
    money = plan(monthly_token_limit=0, daily_token_cap_pct=0.0, identity_daily_token_cap_pct=0.0)
    guard, meter, fine = ledger(PlanCatalogue({"seed": money}, fallback_id="seed"))
    await spend(meter, 3_900_000, "run-1")
    await guard.authorize_turn("acme")
    real = fine.record_many

    async def down(rows):
        raise ConnectionError("no answer")
    fine.record_many = down
    with pytest.raises(LedgerWriteError) as lost:
        await spend(meter, 200_000, "run-2")
    with pytest.raises(QuotaExceededError) as refused:                 # not even ALLOW lets this through
        await guard.authorize_turn("acme")
    assert refused.value.reason is UnverifiedReason.LEDGER
    fine.record_many = real
    await meter.record_events(lost.value.rows, tenant_id="acme")
    with pytest.raises(QuotaExceededError) as refused:
        await guard.authorize_turn("acme")
    assert refused.value.reason is BudgetReason.TENANT_DAILY           # 4.10 of 4.00


@pytest.mark.parametrize("limit, runs", [(0, True), (600_000, False)])
async def test_the_gate_and_the_meters_own_limit_agree_on_an_allowance(limit, runs):
    open_days = plan(monthly_token_limit=limit, daily_budget_brl=0.0, identity_daily_budget_brl=0.0,
                     daily_token_cap_pct=0.0, identity_daily_token_cap_pct=0.0, daily_caps_fixed=False,
                     identity_daily_caps_fixed=False)
    guard, meter, _ = ledger(PlanCatalogue({"seed": open_days}, fallback_id="seed"))
    hard = Meter(meter._store, events=None, rules=LedgerRules(unstamped_rate=1.0), book=BOOK,
                 embedding_model="local:vec", fallback_rate=1.0, period_fn=lambda: "2031-04",
                 plan_for=lambda scope: open_days.as_meter_plan(), hard_limit=True)
    await spend(meter, 600_000, "run-1")
    assert await hard.allow("acme") is runs
    if runs:
        await guard.authorize_turn("acme")
    else:
        with pytest.raises(QuotaExceededError):
            await guard.authorize_turn("acme")


async def test_the_biller_charges_what_the_ledger_counted_once():
    _, meter, _ = ledger(PlanCatalogue({"seed": SEED}, fallback_id="seed"))
    await spend(meter, 9_000_000, "run-1")
    world = World()

    async def terms_of(tenant_id, period):
        return PeriodTerms(period, 2_000_000, 2.5, 0.5)
    over = OverageBiller(meter, Store(subscription()), world, terms_of=terms_of, exempt=(),
                         customer_of=lambda sub: sub.customer, closed_period=lambda: "2031-04",
                         currency="eur", charge=True, charge_of=world.charge_of)
    assert await over.bill_tenant("acme") == 17.5
    assert (await over.settle("acme")).status is OverageStatus.ALREADY_BILLED and len(world.items) == 1
