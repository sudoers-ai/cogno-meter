"""Invented customers' whole lives, with a provider that tells the truth and delivers it badly.

:class:`Life` is that provider and one customer: it knows which subscriptions exist, at which price, and
whether each is live. Its events arrive late, twice and out of order, some of its answers fail, and an
event answered with an error comes again for three days. The host does what ``docs/HOST_INTEGRATION.md``
asks, and nothing more. Whenever no event is left to deliver, and at the end of every life, the plan in force is compared with the
truth in BOTH directions, because a rule that closes one is the easiest way to open the other; so is
the day it is paid through.

A life can also have five days in which the host is down, long enough for the provider to give events up.
What the host does then is the code of the guide, taken from the guide and run.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from heapq import heappop, heappush
from itertools import count
from pathlib import Path
from random import Random
from types import ModuleType, SimpleNamespace

import pytest

from cogno_meter import (
    InMemorySubscriptionStore,
    Plan,
    Subscription,
    apply_billing_event,
    live_plan_id,
    subscription_expired,
)
from cogno_meter.stripe_gateway import PaymentProviderError, StripeBillingGateway

FIRST = datetime(2030, 1, 1, tzinfo=timezone.utc)
HOUR, DAY = 60, 24 * 60                                             # the clock counts minutes
PLANS = {"starter": Plan("Starter", 10, 0.0), "silver": Plan("Silver", 500, 0.7, 10.0),
         "gold": Plan("Gold", 1_000, 0.5, 30.0), "gold_year": Plan("Gold, yearly", 1_000, 0.5, 300.0)}
PRICES = {"silver": "price_s", "gold": "price_g", "gold_year": "price_y"}
WORTH = {"starter": 0, "silver": 1, "gold": 2, "gold_year": 2}
LENGTH = {"gold_year": 365 * DAY}                                    # every other price is monthly
OTHER = "a price the host never mapped"
AGAIN = (1 * HOUR, 3 * HOUR, 8 * HOUR, 24 * HOUR, 36 * HOUR)         # an event answered with an error
#: The outcomes the guide says to answer with an error.
COME_AGAIN = {"unknown_customer", "unknown_plan", "unknown_purchase", "not_read_back"}
#: How many of an invoice's lines its webhook carries.
SHOWN = 10
DOWN = 5 * DAY
GUIDE = (Path(__file__).parents[2] / "docs" / "HOST_INTEGRATION.md").read_text(encoding="utf-8")


def every(rows, clock):
    return rows


def only_what_ran_out(rows, clock):
    return [row for row in rows if subscription_expired(row, now=clock)]


class Life:
    def __init__(self, seed: int, swept=None) -> None:
        self.rng, self.now, self.order = Random(seed), 0, count()
        self.agenda: list = []
        self.undelivered = 0
        self.down, self.lost = False, []
        self.subs: dict = {}                                        # as the provider would answer now
        self.story: list = []
        self.wrong: Counter = Counter()
        self.old_api = self.rng.random() < 0.4
        self.store, self.lock = InMemorySubscriptionStore(), asyncio.Lock()
        sdk = self.sdk = ModuleType("stripe")
        sdk.Webhook = SimpleNamespace(construct_event=lambda body, signature, secret: None)
        sdk.Subscription = SimpleNamespace(retrieve=self.read)
        sdk.checkout = SimpleNamespace(Session=SimpleNamespace(
            retrieve=lambda session_id, **options: self.session(self.subs[session_id])))
        self.gateway = StripeBillingGateway(
            api_key="key-1", webhook_secret="secret-1", price_map=PRICES, unknown_price_plan_id="starter",
            billing_page="https://panel.example.com", now=self.clock)
        if swept is not None:
            first = Random(f"the outage of {seed}").randint(2, 150) * DAY
            self.later(first, self.goes_down)
            self.later(first + DOWN, self.comes_back, swept)

    # ── time ──────────────────────────────────────────────────────────────────────────────

    def clock(self) -> datetime:
        return FIRST + timedelta(minutes=self.now)

    def stamp(self, minute: int) -> int:
        return int(FIRST.timestamp()) + 60 * minute

    def later(self, minutes: int, what, *args) -> None:
        heappush(self.agenda, (self.now + minutes, next(self.order), what, args))

    async def live_through(self, days: int) -> Counter:
        while self.agenda and self.agenda[0][0] <= days * DAY:
            self.now, _, what, args = heappop(self.agenda)
            await self.compare()                                    # time alone changes the answer too
            done = what(*args)
            if done is not None:
                await done
            await self.compare()
        # and then whatever is still on its way arrives, in its order, while nothing else happens
        while self.agenda:
            _, _, what, args = heappop(self.agenda)
            if what == self.deliver:
                await what(*args)
        assert not self.undelivered
        await self.compare()
        return self.wrong

    # ── what the provider answers, and what it sends ──────────────────────────────────────

    def read(self, sub_id: str, **options) -> dict:
        if self.rng.random() < 0.15:
            raise ConnectionError("somebody else's text")
        return self.subscription(self.subs[sub_id])

    def subscription(self, sub) -> dict:
        end = {"current_period_end": self.stamp(sub.until)}
        price = {"id": PRICES.get(sub.plan, "price_other"), "currency": "brl", "unit_amount": 100}
        return {"id": sub.id, "customer": sub.customer, "status": sub.status,
                "cancel_at_period_end": sub.leaving,
                "items": {"data": [{"price": price, **({} if self.old_api else end)}]},
                **(end if self.old_api else {})}

    def session(self, sub) -> dict:
        return {"mode": "subscription", "payment_status": sub.payment, "subscription": sub.id,
                "customer": sub.customer, "client_reference_id": "acme", "currency": "brl",
                "amount_total": 100 if sub.payment == "paid" else 0}

    def line(self, kind: str, amount: int, end: int, proration: bool = False) -> dict:
        period = {"start": self.stamp(self.now), "end": self.stamp(end)}
        if self.old_api:
            return {"amount": amount, "period": period, "proration": proration,
                    "type": "subscription" if kind == "subscription" else "invoiceitem"}
        details = f"{kind}_item_details"
        return {"amount": amount, "period": period,
                "parent": {"type": details, details: {"proration": proration}}}

    def invoice(self, sub, *lines, kind: str = "paid", billed: bool = True) -> None:
        named = sub.id if billed else None
        self.tell(f"invoice.{kind}", {
            "customer": sub.customer, "currency": "brl", "lines": {"data": list(lines[:SHOWN])},
            "amount_paid": max(0, sum(line["amount"] for line in lines)),
            **({"subscription": named} if self.old_api else
               {"parent": {"subscription_details": {"subscription": named}} if named else None})})

    def one_off(self) -> dict:
        """An item somebody added to the invoice, with a period of its own that can be a long one."""
        return self.line("invoice", 450, self.now + self.rng.choice((0, 0, 400 * DAY)))

    def updated(self, sub) -> None:
        self.tell("customer.subscription.updated", self.subscription(sub))

    def tell(self, kind: str, obj: dict) -> None:
        body = json.dumps({"type": kind, "created": self.stamp(self.now), "data": {"object": obj}}).encode()
        self.story.append((self.now / DAY, kind, obj.get("id") or obj.get("subscription"), obj.get("status")))
        for copy in range(self.rng.choice((1, 1, 1, 2))):
            self.undelivered += 1
            self.later(self.rng.choice((0, 1, 5, 90, 30 * HOUR, *(12 * DAY,) * copy)), self.deliver, body, 0)

    # ── the host ──────────────────────────────────────────────────────────────────────────

    async def deliver(self, body: bytes, tries: int) -> None:
        self.undelivered -= 1
        try:
            if self.down:
                outcome, refused = "nobody there", True
            else:
                outcome = await self.apply(await self.gateway.verify_and_parse(body, "signature"))
                refused = outcome in COME_AGAIN
        except PaymentProviderError as exc:
            outcome, refused = str(exc), True
        self.story.append((self.now / DAY, "  received", json.loads(body)["type"], tries, outcome))
        if refused and tries < len(AGAIN):
            self.undelivered += 1
            self.later(AGAIN[tries], self.deliver, body, tries + 1)
        elif self.down:
            self.lost.append(body)

    def goes_down(self) -> None:
        self.down = True
        self.story.append((self.now / DAY, "THE HOST IS DOWN"))

    async def comes_back(self, swept) -> None:
        """The guide's own code, over the rows ``swept`` gives it, once the lost checkouts are sent again."""
        self.down = False
        self.story.append((self.now / DAY, "THE HOST IS BACK", len(self.lost), "events lost"))
        for body in self.lost:
            if json.loads(body)["type"].startswith("checkout.session."):
                self.undelivered += 1
                await self.deliver(body, 0)
        block, = [code for code in re.findall(r"```python\n(.*?)```", GUIDE, re.S) if "def sweep(" in code]
        host = {"gateway": self.gateway, "store": self.store, "plans": PLANS, "tell_a_person": lambda *_: None,
                "customer_lock": lambda tenant_id: self.lock}
        exec(block, host)                                           # noqa: S102 — our own guide
        row = await self.store.get("acme")
        rows = swept([row] if row is not None else [], self.clock)
        while rows:
            rows = await host["sweep"](rows)
        self.story.append((self.now / DAY, "SWEPT", await self.store.get("acme")))
        if not any(what == self.deliver and b"checkout.session." in args[0] for _, _, what, args in self.agenda):
            await self.compare(quiet=True)                          # whatever else is on its way

    async def browser_returns(self, sub) -> None:
        if self.down:
            return
        try:
            event = await self.gateway.verify_checkout(sub.id)
        except PaymentProviderError:
            return
        if event.tenant_id == "acme":
            self.story.append((self.now / DAY, "  browser", sub.id, await self.apply(event)))

    async def apply(self, event) -> str:
        outcome = await apply_billing_event(
            event, subscriptions=self.store, plans=PLANS, default_plan_id="starter", gateway=self.gateway)
        return outcome.value

    async def compare(self, quiet: bool = False) -> None:
        if self.down or self.undelivered and not quiet:
            return
        row = await self.store.get("acme")
        has = live_plan_id(row, default_plan_id="starter", now=self.clock)
        paid = [sub.plan for sub in self.subs.values() if sub.status in ("active", "trialing")]
        if row is not None and row.granted_by:
            paid.append(live_plan_id(self.courtesy, default_plan_id="starter", now=self.clock))
        right = max((WORTH.get(plan, 0) for plan in paid), default=0)
        sub = self.subs.get(row.stripe_subscription_id) if row is not None else None
        until = "" if sub is None else (FIRST + timedelta(minutes=sub.until)).isoformat()
        for word, off in (("less than is paid for", WORTH[has] < right),
                          ("more than is paid for", WORTH[has] > right),
                          ("a date nobody paid for", WORTH[has] > 0 and until not in ("", row.expires_at))):
            if off and not self.wrong[word]:
                self.wrong[word] = 1
                self.story.append((self.now / DAY, "WRONG", word, has, paid))

    # ── the customer ──────────────────────────────────────────────────────────────────────

    async def begin(self) -> None:
        """No row, the free plan, or a courtesy that ends — and then a few things, days apart."""
        start = self.rng.choice(("nothing", "free", "courtesy", "nothing", "courtesy to a known customer"))
        if start != "nothing":
            plan = "starter" if start == "free" else "gold"
            self.courtesy = Subscription(
                "acme", plan, name=PLANS[plan].name, status="active",
                monthly_token_limit=PLANS[plan].monthly_token_limit,
                stripe_customer_id="cus_1" if start.endswith("known customer") else "",
                **({} if start == "free" else {"granted_by": "admin", "granted_at": FIRST.isoformat(),
                                               "expires_at": (FIRST + timedelta(days=20)).isoformat()}))
            await self.store.put(self.courtesy)
        self.story.append((0, start))
        day = 0
        for step in range(self.rng.randint(2, 7)):
            # each at a minute of the day of its own: nothing happens in the second a period ends
            self.later(day * DAY + 7 * step, self.do_something)
            day += self.rng.randint(1, 25)

    async def do_something(self) -> None:
        mine = [sub for sub in self.subs.values() if sub.plan != OTHER and sub.status not in (
            "canceled", "incomplete_expired")]
        if self.rng.random() < 0.25:
            return self.buy(OTHER)
        if not mine:
            row = await self.store.get("acme")
            if row is None or row.status == "canceled" or row.stripe_subscription_id in ("", None) or (
                    self.subs[row.stripe_subscription_id].status == "canceled"):
                self.buy(self.rng.choice(tuple(PRICES)))
            return
        sub = mine[0]
        if sub.status == "past_due":
            return self.change(sub)                                 # buys on, with a bill still open
        if sub.status != "active":
            return
        what = self.rng.choice((self.change, self.change, self.leave, self.end, self.item_alone))
        what(sub)

    def buy(self, plan: str) -> None:
        how = self.rng.choice(("card", "card", "slip", "trial", "coupon"))
        customer = self.rng.choice(("cus_1", "cus_1", f"cus_{len(self.subs) + 2}"))
        sub = SimpleNamespace(
            id=f"sub_{len(self.subs) + 1}", customer=customer, plan=plan, leaving=False,
            status={"slip": "incomplete", "trial": "trialing"}.get(how, "active"),
            payment={"slip": "unpaid", "card": "paid"}.get(how, "no_payment_required"),
            until=self.now + (
                self.rng.choice((1, 3, 14)) * DAY if how == "trial" else LENGTH.get(plan, 30 * DAY)))
        self.subs[sub.id] = sub
        self.story.append((self.now / DAY, "BUYS", plan, how, sub.id, customer))
        self.tell("checkout.session.completed", self.session(sub))
        if self.rng.random() < 0.3:
            self.later(1, self.browser_returns, sub)
        if how == "slip":
            return self.later(self.rng.randint(1, 5) * DAY, self.slip_clears, sub)
        self.invoice(sub, self.line("subscription", 100 if how == "card" else 0, sub.until))
        self.later(sub.until - self.now, self.period_ends, sub)

    def slip_clears(self, sub) -> None:
        if self.rng.random() < 0.25:
            sub.status = "incomplete_expired"
            self.tell("checkout.session.async_payment_failed", self.session(sub))
            return self.updated(sub)
        sub.payment = "paid"
        self.tell("checkout.session.async_payment_succeeded", self.session(sub))
        self.later(self.rng.choice((0, 0, 2, 5 * HOUR)), self.pays, sub)     # live a moment later
        self.later(sub.until - self.now, self.period_ends, sub)

    def pays(self, sub, *extra) -> None:
        if sub.status == "canceled":
            return
        sub.status = "active"
        self.updated(sub)
        self.invoice(sub, *extra, self.line("subscription", 100, sub.until))

    def settles(self, sub, until) -> None:
        """The bill of one period is paid at last. What the subscription is follows its LATEST bill, so an
        older one ends no debt, and takes nothing from what was bought since."""
        if sub.status == "past_due" and until == sub.until:
            return self.pays(sub)
        if sub.status != "canceled":
            self.invoice(sub, self.line("subscription", 100, until))

    def period_ends(self, sub) -> None:
        if sub.status not in ("active", "trialing", "past_due") or self.now < sub.until:
            return
        if sub.leaving:
            return self.end(sub)
        trial, luck = sub.status == "trialing", self.rng.random()
        sub.until = self.now + LENGTH.get(sub.plan, 30 * DAY)
        self.later(sub.until - self.now, self.period_ends, sub)
        if luck < 0.7:
            return self.pays(sub, *(self.one_off() for _ in range(self.rng.choice((0, 0, 1, 3, SHOWN)))))
        sub.status = "paused" if trial and luck < 0.85 else "past_due"
        self.updated(sub)
        if sub.status == "past_due":
            self.invoice(sub, self.line("subscription", 100, sub.until), kind="payment_failed")
            if self.rng.random() < 0.6:                             # soon, or after the next bill
                return self.later(self.rng.choice((2, 5, 20, 33)) * DAY, self.settles, sub, sub.until)
        self.later(self.rng.randint(1, 6) * DAY, self.rng.choice((self.pays, self.end)), sub)

    def change(self, sub) -> None:
        """Another plan, in the provider's portal: the unused part back, the rest of the period charged."""
        old, before = sub.plan, sub.until
        sub.plan = self.rng.choice([plan for plan in PRICES if plan != old])
        self.story.append((self.now / DAY, "CHANGES", old, sub.plan))
        lines = [self.line("invoice", -70, before, True)]
        if LENGTH.get(old) == LENGTH.get(sub.plan):
            lines.append(self.line("invoice", 90, before, True))
        else:
            if self.rng.random() < 0.3:                             # a charge left from an earlier change
                lines += [self.line("invoice", 90, before, True), self.line("invoice", -90, before, True)]
            sub.until, sub.status = self.now + LENGTH.get(sub.plan, 30 * DAY), "active"
            lines.append(self.line("subscription", 100, sub.until))
            self.later(sub.until - self.now, self.period_ends, sub)
        self.updated(sub)
        self.invoice(sub, *lines)

    def leave(self, sub) -> None:
        sub.leaving = not sub.leaving
        self.updated(sub)

    def end(self, sub) -> None:
        if sub.status != "canceled":
            sub.status = "canceled"
            self.tell("customer.subscription.deleted", self.subscription(sub))

    def item_alone(self, sub) -> None:
        self.invoice(sub, self.one_off(), billed=False)


async def lives(seeds, **options) -> "tuple[Counter, dict]":
    """How many lives went wrong each way, and their stories."""
    wrong: Counter = Counter()
    stories: dict = {}
    for seed in seeds:
        life = Life(seed, **options)
        sys.modules["stripe"] = life.sdk
        await life.begin()
        found = await life.live_through(200)
        wrong.update(found)
        for word in found:
            stories.setdefault(word, []).append((seed, life.story))
    return wrong, stories


@pytest.mark.parametrize("many,options", [(1_000, {}), (500, {"swept": every})],
                         ids=["always there", "down for five days"])
def test_nobody_has_less_or_more_than_they_pay_for(monkeypatch, many, options):
    monkeypatch.setitem(sys.modules, "stripe", ModuleType("stripe"))
    wrong, stories = asyncio.run(lives(range(many), **options))
    for word, told in stories.items():
        print(word, *min((story for _, story in told), key=len), sep="\n    ")
    assert not wrong


def test_asking_only_for_what_ran_out_is_not_enough(monkeypatch):
    """Why the guide says EVERY row, and that these lives can tell the difference."""
    monkeypatch.setitem(sys.modules, "stripe", ModuleType("stripe"))
    wrong, _ = asyncio.run(lives(range(200), swept=only_what_ran_out))
    assert wrong["less than is paid for"] and wrong["more than is paid for"]
