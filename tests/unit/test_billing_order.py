"""The same few facts, told in every order: the row must end on what the provider says is true.

:class:`Provider` is one customer's subscription at a payment provider. Each thing that happens to it
sends the webhooks it really sends, each with what was true at that moment, and :func:`tell` delivers
them mixed: in any order, some twice, one after everything else, and in between the next things that
happen. Some reads fail, and an event answered with an error comes again.

After every delivery the plan in force and its date are compared with the truth. ``test_billing_simulation``
follows whole lives day by day; here the lives are short, and the orders are many.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import permutations
from random import Random
from types import ModuleType, SimpleNamespace

import pytest

from cogno_meter import InMemorySubscriptionStore, Plan, apply_billing_event, live_plan_id
from cogno_meter.stripe_gateway import PaymentProviderError, StripeBillingGateway

FIRST = datetime(2030, 1, 1, tzinfo=timezone.utc)
PLANS = {"starter": Plan("Starter", 10, 0.0), "silver": Plan("Silver", 500, 0.7, 10.0),
         "gold": Plan("Gold", 1_000, 0.5, 30.0), "gold_year": Plan("Gold, yearly", 1_000, 0.5, 300.0)}
PRICES = {"silver": "price_s", "gold": "price_g", "gold_year": "price_y"}
WORTH = {"starter": 0, "silver": 1, "gold": 2, "gold_year": 2}
SHOWN = 10                                          # the lines of an invoice that a webhook carries
AGAIN = {"unknown_customer", "unknown_plan", "unknown_purchase", "not_read_back"}


class Provider:
    """One subscription and its invoices. It owes when its LATEST invoice is not paid: paying an older
    one changes nothing, and a new one that is paid ends the debt with the old one still open."""

    def __init__(self, unread: float = 0.0, rng: "Random | None" = None) -> None:
        self.day, self.status, self.plan, self.until, self.leaving = 0, "", "gold", 0, False
        self.invoices: list = []
        self.sent: list = []
        self.unread, self.rng = unread, rng or Random(0)
        self.store = InMemorySubscriptionStore()
        sdk = self.sdk = ModuleType("stripe")
        sdk.Webhook = SimpleNamespace(construct_event=lambda body, signature, secret: None)
        sdk.Subscription = SimpleNamespace(retrieve=self.read)
        self.gateway = StripeBillingGateway(
            api_key="key-1", webhook_secret="secret-1", price_map=PRICES, unknown_price_plan_id="starter",
            billing_page="https://panel.example.com", now=self.clock)

    def clock(self) -> datetime:
        return FIRST + timedelta(days=self.day)

    def stamp(self, day: int) -> int:
        return int((FIRST + timedelta(days=day)).timestamp())

    # ── what it answers, and what it sends ────────────────────────────────────────────────

    def read(self, sub_id: str, **options) -> dict:
        if self.rng.random() < self.unread:
            raise ConnectionError("somebody else's text")
        return self.now()

    def now(self) -> dict:
        price = {"id": PRICES[self.plan], "currency": "brl", "unit_amount": 100}
        return {"id": "sub_1", "customer": "cus_1", "status": self.status,
                "cancel_at_period_end": self.leaving,
                "items": {"data": [{"price": price, "current_period_end": self.stamp(self.until)}]}}

    def tell(self, kind: str, obj: dict) -> None:
        self.sent.append(json.dumps({"type": kind, "created": self.stamp(self.day),
                                     "data": {"object": obj}}).encode())

    def updated(self) -> None:
        self.tell("customer.subscription.updated", self.now())

    def invoice(self, invoice: dict, kind: str = "paid") -> None:
        def line(what: str, end: int) -> dict:
            return {"amount": 100, "period": {"end": self.stamp(end)}, "parent": {"type": what, what: {}}}
        lines = [*(line("invoice_item_details", self.day) for _ in range(invoice["items"])),
                 line("subscription_item_details", invoice["until"])]
        self.tell(f"invoice.{kind}", {
            "customer": "cus_1", "currency": "brl", "amount_paid": 100, "lines": {"data": lines[:SHOWN]},
            "parent": {"subscription_details": {"subscription": "sub_1"}}})

    # ── what happens to it ────────────────────────────────────────────────────────────────

    def bill(self, paid: bool, items: int = 0) -> None:
        """A new invoice for the period the subscription is in, and what it does to the status."""
        self.invoices.append({"until": self.until, "paid": paid, "items": items})
        self.status = "active" if paid else "past_due"
        self.updated()
        self.invoice(self.invoices[-1], "paid" if paid else "payment_failed")

    def created(self) -> None:
        self.status, self.until = "active", self.day + self.length()
        self.tell("checkout.session.completed", {
            "mode": "subscription", "payment_status": "paid", "subscription": "sub_1", "customer": "cus_1",
            "client_reference_id": "acme", "currency": "brl", "amount_total": 100})
        self.bill(True)

    def length(self) -> int:
        return 365 if self.plan == "gold_year" else 30

    def renewed(self, paid: bool = True, items: int = 0) -> None:
        self.day = max(self.day, self.until)
        if self.leaving:
            return self.cancelled_now()
        self.until = self.day + self.length()
        self.bill(paid, items)

    def renewed_with_many_items(self) -> None:
        self.renewed(items=SHOWN)

    def payment_failed(self) -> None:
        self.renewed(paid=False)

    def paid(self) -> None:
        """The OLDEST unpaid invoice is paid. One that was sent already is told again."""
        owed = next((one for one in self.invoices if not one["paid"]), self.invoices[-1])
        owed["paid"] = True
        if owed is self.invoices[-1] and self.status == "past_due":
            self.status = "active"
            self.updated()
        self.invoice(owed)

    def change(self, plan: str) -> None:
        """A change of length starts a period and is charged at once, whatever is still owed."""
        before, self.plan = self.length(), plan
        if self.length() == before:
            return self.updated()
        self.until = self.day + self.length()
        self.bill(True)

    def upgraded(self) -> None:
        self.change("gold" if self.plan == "silver" else "gold_year")

    def downgraded(self) -> None:
        self.change("gold" if self.plan == "gold_year" else "silver")

    def cancelled_at_period_end(self) -> None:
        self.leaving = not self.leaving
        self.updated()

    def cancelled_now(self) -> None:
        self.status = "canceled"
        self.tell("customer.subscription.deleted", self.now())

    def refunded(self) -> None:
        """Money back for an invoice. The subscription is what it was, and stays the provider's word."""
        self.tell("charge.refunded", {"customer": "cus_1", "amount_refunded": 100})

    # ── the host, and how far it is from the truth ────────────────────────────────────────

    async def deliver(self, body: bytes) -> str:
        sys.modules["stripe"] = self.sdk
        try:
            event = await self.gateway.verify_and_parse(body, "signature")
        except PaymentProviderError:
            return "unknown_plan"
        return (await apply_billing_event(event, subscriptions=self.store, plans=PLANS,
                                          default_plan_id="starter", gateway=self.gateway)).value

    async def off(self) -> "dict[str, bool]":
        """Each way the row can be wrong, now."""
        row = await self.store.get("acme")
        has = WORTH[live_plan_id(row, default_plan_id="starter", now=self.clock)]
        live = self.status == "active" and self.clock() <= FIRST + timedelta(days=self.until)
        right = WORTH[self.plan] if live else 0
        day = (datetime.fromisoformat(row.expires_at) - FIRST).days if row and row.expires_at else None
        return {"a payer was cut": has < right, "a non-payer was served": has > right,
                "the period is shorter than what was paid": live and day is not None and day < self.until,
                "the period is longer than what was paid": live and day is not None and day > self.until}

    async def differs(self) -> bool:
        """Is the row, now, anything but the subscription the provider has? With every event heard."""
        row = await self.store.get("acme")
        if self.status == "canceled":
            return row is not None and (row.status, row.plan_id) != ("canceled", "starter")
        end = (FIRST + timedelta(days=self.until)).isoformat()
        return row is None or (row.status, row.plan_id, row.expires_at, row.cancel_at_period_end) != (
            self.status, self.plan, end, self.leaving)


HAPPENS = ("paid", "renewed", "renewed_with_many_items", "upgraded", "downgraded", "payment_failed",
           "cancelled_at_period_end", "cancelled_now", "refunded")


async def tell(seed: int) -> "tuple[Counter, list]":
    """One order: up to five things that happened, everything they sent delivered mixed."""
    rng = Random(seed)
    one = Provider(unread=rng.choice((0, 0, 0.3)), rng=rng)
    one.created()
    happens = rng.choices(HAPPENS, k=rng.randint(0, 4))
    pending: list = []                                              # (the event, how often it was refused)
    refused: list = []
    late, sent, wrong, story = None, 0, Counter(), ["created"]
    while True:
        for body in one.sent[sent:]:
            pending += [(body, 0)] * rng.choice((1, 1, 1, 2))
        sent = len(one.sent)
        if one.status == "canceled":
            happens = []
        if late is None and pending and happens and rng.random() < 0.3:
            late = pending.pop(rng.randrange(len(pending)))         # held until nothing else is left
        if happens and (not pending or rng.random() < 0.4):
            story.append(happens.pop())
            one.day += rng.randint(0, 3)
            getattr(one, story[-1])()
            continue
        if not pending:
            pending, refused, late = [*([late] if late else []), *refused], [], None
            if not pending:
                break
        body, tries = pending.pop(rng.randrange(min(5, len(pending))))
        before = await one.off()
        outcome = await one.deliver(body)
        after = await one.off()
        story.append(f"  {json.loads(body)['type']} -> {outcome}")
        if outcome in AGAIN and tries < 12:
            refused.append((body, tries + 1))
        wrong.update(f"an event did it: {word}" for word in after if after[word] and not before[word])
    wrong.update(word for word, off in (await one.off()).items() if off)
    wrong.update(["the last row is not what the provider says"] * await one.differs())
    return Counter(dict.fromkeys(wrong, 1)), story


async def orders(seeds) -> "tuple[Counter, dict]":
    """In how many orders each thing went wrong, and the shortest story of it."""
    wrong: Counter = Counter()
    stories: dict = {}
    for seed in seeds:
        found, story = await tell(seed)
        wrong.update(found)
        for word in found:
            stories[word] = min(stories.get(word, story), story, key=len)
    return wrong, stories


def test_every_order_ends_on_what_the_provider_says(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "stripe", ModuleType("stripe"))
    caplog.set_level(logging.ERROR)
    wrong, stories = asyncio.run(orders(range(2_000)))
    for word, story in stories.items():
        print(word, *story, sep="\n    ")
    assert not wrong


# ── the orders that cost somebody a plan, by name ─────────────────────────────────────────

async def hear(one, *kinds):
    """Deliver, in the order given, the events of these kinds that were sent and not heard yet."""
    for kind in kinds:
        body = next(body for body in one.sent if json.loads(body)["type"] == kind)
        one.sent.remove(body)
        assert await one.deliver(body) == "applied"


async def row_of(one):
    row = await one.store.get("acme")
    return (live_plan_id(row, default_plan_id="starter", now=one.clock),
            (datetime.fromisoformat(row.expires_at) - FIRST).days)


CHECKOUT, UPDATED = "checkout.session.completed", "customer.subscription.updated"
PAID, FAILED = "invoice.paid", "invoice.payment_failed"


@pytest.fixture
def one(monkeypatch):
    """A customer on gold, paid through day 30, everything heard."""
    provider = Provider()
    monkeypatch.setitem(sys.modules, "stripe", provider.sdk)
    provider.created()
    asyncio.run(hear(provider, CHECKOUT, UPDATED, PAID))
    return provider


@pytest.mark.asyncio
async def test_an_old_bill_paid_late_does_not_shorten_the_year_bought_since(one):
    one.payment_failed()                                            # day 30
    await hear(one, UPDATED, FAILED)
    assert await row_of(one) == ("starter", 60)
    one.day = 31
    one.upgraded()                                                  # and the year is paid at once
    await hear(one, UPDATED, PAID)
    assert await row_of(one) == ("gold_year", 396)
    one.day = 33
    one.paid()                                                      # the bill of day 30
    await hear(one, PAID)
    assert await row_of(one) == ("gold_year", 396)


@pytest.mark.asyncio
async def test_an_old_bill_refused_again_does_not_cut_the_year_bought_since(one):
    one.payment_failed()
    one.day = 31
    one.upgraded()
    await hear(one, UPDATED, FAILED, UPDATED, PAID)
    one.day = 33
    one.invoice(one.invoices[1], "payment_failed")                  # the provider tries the old bill again
    await hear(one, FAILED)
    assert await row_of(one) == ("gold_year", 396)


@pytest.mark.asyncio
async def test_a_renewal_with_eleven_lines_heard_first_does_not_cut_who_paid_it(one):
    """The subscription's own line is the eleventh, and the webhook carries ten."""
    one.renewed(items=SHOWN)
    assert len(json.loads(one.sent[-1])["data"]["object"]["lines"]["data"]) == SHOWN
    await hear(one, PAID)
    assert await row_of(one) == ("gold", 60)
    await hear(one, UPDATED)
    assert await row_of(one) == ("gold", 60)


@pytest.mark.asyncio
async def test_paying_the_older_of_two_bills_gives_nothing(one):
    one.payment_failed()
    one.payment_failed()                                            # day 60: two months are owed
    one.day = 62
    one.paid()
    await hear(one, UPDATED, FAILED, UPDATED, FAILED, PAID)
    assert await row_of(one) == ("starter", 90)
    one.paid()                                                      # and now the other
    await hear(one, PAID, UPDATED)
    assert await row_of(one) == ("gold", 90)


@pytest.mark.parametrize("told", [
    ("payment_failed", "upgraded", "paid"), ("payment_failed", "payment_failed", "paid"),
    ("renewed_with_many_items", "downgraded"), ("upgraded", "downgraded", "cancelled_at_period_end"),
    ("payment_failed", "paid", "refunded"), ("renewed", "cancelled_now")], ids=" ".join)
def test_whatever_the_order_the_last_word_is_the_providers(monkeypatch, told):
    """Every order of the last five events sent, the last of them told once more at the end."""
    ends = set()
    for order in permutations(range(5)):
        provider = Provider()
        monkeypatch.setitem(sys.modules, "stripe", provider.sdk)
        provider.created()
        for what in told:
            provider.day += 1
            getattr(provider, what)()
        first, last = provider.sent[:-5], provider.sent[-5:]

        async def all_told():
            for body in (*first, *(last[place] for place in order), last[-1]):
                await provider.deliver(body)
            return await provider.differs()

        ends.add(asyncio.run(all_told()))
    assert ends == {False}


@pytest.mark.asyncio
async def test_a_provider_that_does_not_answer_costs_nobody_anything(one):
    one.payment_failed()
    one.unread = 1.0
    failed, refused = await one.store.get("acme"), [body for body in one.sent]
    assert [await one.deliver(body) for body in refused] == ["not_read_back"] * 2
    assert await one.store.get("acme") == failed
    one.unread = 0.0
    assert await one.deliver(refused[1]) == "applied"               # the provider sends it again
    assert await row_of(one) == ("starter", 60)
    one.sent.clear()
    one.paid()                                                      # nobody hears of it, so the host asks
    event = await one.gateway.read_subscription("sub_1")
    assert await apply_billing_event(event, subscriptions=one.store, plans=PLANS, default_plan_id="starter")
    assert await row_of(one) == ("gold", 60)
