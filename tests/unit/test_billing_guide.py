"""The code that ``docs/HOST_INTEGRATION.md`` asks a host to write, taken from the guide and run. (The sweep
after an outage is run by the lives of ``test_billing_simulation.py``.)"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from cogno_meter import (
    EVENT_INVOICE_PAID,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
    InMemorySubscriptionStore,
    Plan,
    Subscription,
    apply_billing_event,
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
