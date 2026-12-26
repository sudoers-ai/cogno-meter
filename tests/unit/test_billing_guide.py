"""The code that ``docs/HOST_INTEGRATION.md`` asks a host to write, taken from the guide and run, and the
README's programs. (The sweep after an outage is run by the lives of ``test_billing_simulation.py``.)"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest

from cogno_meter import (
    EVENT_INVOICE_PAID,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
    InMemorySubscriptionStore,
    Plan,
    PriceBook,
    Subscription,
    apply_billing_event,
)
from cogno_meter.ledger import (
    InMemoryUsageEventStore,
    InMemoryUsageStore,
    LedgerRules,
    LedgerWriteError,
    Meter,
)

GUIDE = (Path(__file__).parents[2] / "docs" / "HOST_INTEGRATION.md").read_text(encoding="utf-8")
PLANS = {"starter": Plan("Starter", 10, 0.0), "gold": Plan("Gold", 1_000, 0.5, 30.0),
         "silver": Plan("Silver", 500, 0.7, 10.0)}
SOLD = Subscription("acme", "silver", name="Silver", status="active", monthly_token_limit=500,
                    stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
                    expires_at="2030-02-01T00:00:00+00:00")


def code(name):
    """What the guide's block that defines ``name`` leaves behind."""
    block, = [found for found in re.findall(r"^ *```python\n(.*?)^ *```", GUIDE, re.S | re.M)
              if f"def {name}(" in found]
    scope: dict = {}
    exec(dedent(block), scope)                                      # noqa: S102 — our own guide
    return scope[name]


async def after_an_update(row):
    """The row, once the provider has spoken of ``sub_1`` again."""
    store = InMemorySubscriptionStore({"acme": row})
    await apply_billing_event(
        BillingEvent(EVENT_SUBSCRIPTION_UPDATED, tenant_id="acme", stripe_subscription_id="sub_1",
                     plan_id="silver", status="active", expires_at="2031-01-01T00:00:00+00:00",
                     read_at="2030-01-09T00:00:00+00:00"),
        subscriptions=store, plans=PLANS, default_plan_id="starter")
    return await store.get("acme")


@pytest.mark.asyncio
@pytest.mark.parametrize("row,refused", [
    (SOLD, True), (replace(SOLD, status="past_due"), True),
    (replace(SOLD, expires_at="2020-01-01T00:00:00+00:00"), True),              # ran out, and still live there
    (replace(SOLD, status="canceled", plan_id="starter"), False), (None, False),
    (Subscription("acme", "starter", status="active"), False),
    (Subscription("acme", "gold", status="active", granted_by="admin"), False)])
async def test_the_guides_check_refuses_every_courtesy_an_event_would_undo(row, refused):
    assert code("courtesy_refused")(row) is refused
    courtesy = replace(row or Subscription("acme", "gold"), plan_id="gold", status="active",
                       granted_by="admin", expires_at="2030-01-15T00:00:00+00:00")
    if not refused:
        courtesy = replace(courtesy, stripe_subscription_id="")                 # as the guide says to write it
    assert (await after_an_update(courtesy) != courtesy) is refused


@pytest.mark.asyncio
async def test_the_guide_names_both_ids_an_event_needs_to_find_its_row():
    invoice = BillingEvent(EVENT_INVOICE_PAID, customer_id="cus_1", stripe_subscription_id="sub_1")
    found = {}
    for column in ("stripe_customer_id", "stripe_subscription_id"):
        store = InMemorySubscriptionStore({"acme": replace(SOLD, **{column: ""})})
        found[column] = (await apply_billing_event(
            invoice, subscriptions=store, plans=PLANS, default_plan_id="starter")).value
        assert f"`{column}`" in GUIDE
    assert found["stripe_customer_id"] == "unknown_customer"
    # and with no subscription on it, the row follows whichever the customer has
    assert found["stripe_subscription_id"] == "not_read_back"


# ── the daily ceiling, with more than one process ─────────────────────────────────────────
class NoRowTaken(InMemoryUsageEventStore):
    async def record_many(self, events):
        raise ConnectionError("no answer")


class Lost:
    """The rows nobody has written yet, where every process looks."""

    def __init__(self):
        self.rows = []

    async def holds(self, tenant_id):
        return any(row.tenant_id == tenant_id for row in self.rows)


def process(totals, fine):
    """One process: a meter of its own, over the stores they share."""
    return Meter(totals, events=fine, rules=LedgerRules(unstamped_rate=1.0), fallback_rate=1.0,
                 book=PriceBook.from_mapping({"llm": {"cloud:big": {"input": 1.0, "output": 1.0}}}),
                 embedding_model="local:vec", period_fn=lambda: "2031-05")


@pytest.mark.asyncio
@pytest.mark.parametrize("which, alone", [(lambda n: n % 16, 40.0), (lambda n: n, 250.0)],
                         ids=["sixteen-processes", "a-process-for-each-turn"])
async def test_a_lost_row_is_known_to_every_process_where_the_guide_says_to_keep_it(which, alone):
    """100 turns of 2.50 under a ceiling of 10.00, and a fine ledger that takes no row."""
    call = SimpleNamespace(stage="answer", model="cloud:big", tokens_in=2_500_000, tokens_out=0,
                           embedding_tokens=0)
    ask = code("spend_of_the_day")
    for shared, limit in ((False, alone), (True, 2.5)):
        totals, fine = InMemoryUsageStore(), NoRowTaken(LedgerRules(unstamped_rate=1.0))
        meters, lost, spent = {}, Lost(), 0.0
        for n in range(100):
            meter = meters.setdefault(which(n), process(totals, fine))
            today = await (ask(meter, lost, "acme") if shared else meter.daily_spend_brl(tenant_id="acme"))
            if today is None or today >= 10.0:
                continue
            spent += 2.5
            with pytest.raises(LedgerWriteError) as caught:
                await meter.record_turn("acme", SimpleNamespace(stage_metrics=[call]), usage_id=f"run-{n}")
            lost.rows += caught.value.rows
        assert spent == limit
    # Written as the guide says, by a process that lost none: on the bill once, and the day is known.
    fine.__class__ = InMemoryUsageEventStore
    other = process(totals, fine)
    await other.record_events(lost.rows, tenant_id="acme")
    lost.rows.clear()
    assert await ask(other, lost, "acme") == 2.5
    assert await totals.total("acme", "2031-05") == 2_500_000


README = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")


def test_a_program_of_the_readme_prints_what_the_readme_says(capsys):
    programs = [found for found in re.findall(r"^```python\n(.*?)^```", README, re.S | re.M)
                if "asyncio.run(" in found]
    assert programs
    for program in programs:
        exec(program, {})                                           # noqa: S102 — our own README
        said = re.findall(r"^ +print\(.*\)  +# (.+)$", program, re.M)
        assert said and capsys.readouterr().out.splitlines() == said
