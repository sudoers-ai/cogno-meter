"""A customer's life with a payment provider, one row per path: each webhook in, and out of it the
plan the customer is really on and the day it is paid through.

Everything runs under the default options. Days are counted from an invented first day, a month is
thirty of them, and the clock stands at the day of the event. The SDK is a scripted module: asked about
a subscription, it says what the events that already HAPPENED made of it (:func:`happens`), so a late one
changes nothing there.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace

import pytest

from cogno_meter import (
    BillingOutcome,
    InMemorySubscriptionStore,
    Plan,
    apply_billing_event,
    live_plan_id,
)
from cogno_meter.stripe_gateway import PaymentProviderError, StripeBillingGateway

FIRST = datetime(2030, 1, 1, tzinfo=timezone.utc)
PLANS = {"starter": Plan("Starter", 10, 0.0), "silver": Plan("Silver", 500, 0.7, 10.0),
         "gold": Plan("Gold", 1_000, 0.5, 30.0), "gold_year": Plan("Gold, yearly", 1_000, 0.5, 300.0)}
PRICES = {"silver": "price_s", "gold": "price_g", "gold_year": "price_y"}

APPLIED, IGNORED = BillingOutcome.APPLIED, BillingOutcome.IGNORED
NOBODY, ANOTHER = BillingOutcome.UNKNOWN_CUSTOMER, BillingOutcome.OTHER_SUBSCRIPTION
ENDED = BillingOutcome.SUBSCRIPTION_ENDED
UNKNOWN, UNSOLD = BillingOutcome.UNKNOWN_PLAN, BillingOutcome.UNKNOWN_PURCHASE
RAISED = "raised, so the provider sends it again"


def moment(day):
    return FIRST + timedelta(days=day)


def stamp(day):
    return int(moment(day).timestamp())


# ── what the provider says, in the shape it says it ───────────────────────────────────────

def _subscription(sub, plan, status, until, cancel=False):
    item = {"price": {"id": PRICES.get(plan, "price_unmapped"), "currency": "brl",
                      "unit_amount": 3_000}, "current_period_end": stamp(until)}
    return {"id": sub, "customer": "cus_1", "status": status, "items": {"data": [item]},
            "cancel_at_period_end": cancel}


def checkout(until, plan="gold", *, payment="paid", status="active", sub="sub_1", kind="completed"):
    """The session, and the subscription as it reads back at that moment."""
    session = {"mode": "subscription", "payment_status": payment, "subscription": sub,
               "customer": "cus_1", "client_reference_id": "acme", "currency": "brl",
               "amount_total": 0 if payment == "no_payment_required" else 3_000}
    return f"checkout.session.{kind}", session, _subscription(sub, plan, status, until)


def updated(until, plan="gold", *, status="active", sub="sub_1", cancel=False):
    return "customer.subscription.updated", _subscription(sub, plan, status, until, cancel), None


def deleted(sub="sub_1"):
    return "customer.subscription.deleted", _subscription(sub, "gold", "canceled", 0), None


def invoice(*lines, sub="sub_1", kind="paid"):
    """``lines`` are ``(amount, the day its period ends)``, in the provider's order."""
    return f"invoice.{kind}", {
        "customer": "cus_1", "currency": "brl", "parent": {"subscription_details": {"subscription": sub}},
        "amount_paid": max(0, sum(amount for amount, _ in lines)),
        "lines": {"data": [{"amount": amount, "period": {"start": stamp(0), "end": stamp(end)}}
                           for amount, end in lines]}}, None


def of(customer, event):
    """The same event, about another of the provider's customers."""
    kind, obj, readable = event
    return kind, {**obj, "customer": customer}, readable


def already(event, is_now):
    """An event of a change whose other events are still on their way: the provider knows it whole."""
    return *event[:2], is_now[1]


def late(day, event):
    """An event that happened on ``day`` and is delivered on the day of its row."""
    return (*event, day)


def happens(truth, kind, obj, readable):
    """What an event, on the day it happens, makes of the subscription it is about."""
    if readable is not None:
        truth[readable["id"]] = readable
    elif kind.startswith("customer.subscription."):
        truth[obj["id"]] = obj
    else:
        sub_id = obj["parent"]["subscription_details"]["subscription"]
        sub = dict(truth.get(sub_id) or _subscription(sub_id, "gold", "active", 0))
        sub["status"] = "active" if kind == "invoice.paid" else "past_due"
        item = dict(sub["items"]["data"][0])
        item["current_period_end"] = max([item["current_period_end"]] + [
            line["period"]["end"] for line in obj["lines"]["data"] if line["amount"] >= 0])
        truth[sub_id] = {**sub, "items": {"data": [item]}}


FREE = "no_payment_required"
LATER, NEVER = "async_payment_succeeded", "async_payment_failed"

# ── path: (day, event, what the caller is told, the plan in force, paid through) ───────────

PATHS = {
    "card": [
        (0, invoice((3_000, 30)), NOBODY, "starter", None),             # before its checkout
        (0, checkout(30), APPLIED, "gold", 30),
        (0, checkout(30), APPLIED, "gold", 30),                         # delivered twice
        (30, updated(60), APPLIED, "gold", 60),
        (30, invoice((3_000, 60)), APPLIED, "gold", 60)],
    "bank slip paid later": [
        (0, checkout(30, payment="unpaid", status="incomplete"), IGNORED, "starter", None),
        (0, updated(30, status="incomplete"), NOBODY, "starter", None),
        (3, invoice((3_000, 30)), NOBODY, "starter", None),
        (3, checkout(30, kind=LATER), APPLIED, "gold", 30),
        (3, updated(30), APPLIED, "gold", 30),
        (30, invoice((3_000, 60)), APPLIED, "gold", 60)],
    "bank slip paid later, on a subscription that is live while it waits": [
        (0, checkout(30, payment="unpaid"), IGNORED, "starter", None),
        (3, checkout(30, payment="unpaid", kind=LATER), APPLIED, "gold", 30)],
    "bank slip paid before its subscription is": [
        (0, checkout(30, payment="unpaid", status="incomplete"), IGNORED, "starter", None),
        (3, checkout(30, kind=LATER, status="incomplete"), RAISED, "starter", None),
        (3, invoice((3_000, 30)), NOBODY, "starter", None),
        (4, late(3, checkout(30, kind=LATER)), APPLIED, "gold", 30),
        (4, late(3, updated(30)), APPLIED, "gold", 30),
        (30, invoice((3_000, 60)), APPLIED, "gold", 60)],
    "a checkout delivered after its subscription stopped being paid": [
        (3, late(0, checkout(33, payment=FREE, status="paused")), APPLIED, "starter", 33),
        (5, invoice((3_000, 35)), APPLIED, "gold", 35)],
    "bank slip expired": [
        (0, checkout(30, payment="unpaid", status="incomplete"), IGNORED, "starter", None),
        (4, checkout(30, payment="unpaid", status="incomplete_expired", kind=NEVER),
         IGNORED, "starter", None),
        (4, updated(30, status="incomplete_expired"), NOBODY, "starter", None),
        (4, deleted(), NOBODY, "starter", None)],
    "bank slip expired, for a customer who has a plan": [
        (0, checkout(30, "silver"), APPLIED, "silver", 30),
        (5, checkout(35, payment="unpaid", status="incomplete", sub="sub_2"), IGNORED, "silver", 30),
        (9, checkout(35, payment="unpaid", status="incomplete_expired", sub="sub_2", kind=NEVER),
         IGNORED, "silver", 30),
        (9, deleted("sub_2"), ANOTHER, "silver", 30)],
    "free trial, then paid": [
        (0, checkout(14, payment=FREE, status="trialing"), APPLIED, "gold", 14),
        (0, invoice((0, 14)), APPLIED, "gold", 14),
        (14, updated(44), APPLIED, "gold", 44),
        (14, invoice((3_000, 44)), APPLIED, "gold", 44)],
    "free trial, then cancelled": [
        (0, checkout(14, payment=FREE, status="trialing"), APPLIED, "gold", 14),
        (5, updated(14, status="trialing", cancel=True), APPLIED, "gold", 14),
        (13, deleted(), APPLIED, "starter", 14),
        (13, checkout(14, payment=FREE, status="canceled"), IGNORED, "starter", 14)],
    "free trial, then nothing to charge it to": [
        (0, checkout(14, payment=FREE, status="trialing"), APPLIED, "gold", 14),
        (14, updated(44, status="paused"), APPLIED, "starter", 44)],
    "discount of the whole price": [
        (0, checkout(30, payment=FREE), APPLIED, "gold", 30),
        (0, invoice((3_000, 30), (-3_000, 30)), APPLIED, "gold", 30),
        (30, invoice((0, 60)), APPLIED, "gold", 60)],
    "monthly upgrade, then downgrade": [
        (0, checkout(30, "silver"), APPLIED, "silver", 30),
        (10, updated(30, "gold"), APPLIED, "gold", 30),
        (10, invoice((-667, 30), (2_000, 30)), APPLIED, "gold", 30),
        (20, updated(30, "silver"), APPLIED, "silver", 30),
        (30, invoice((-1_000, 30), (333, 30), (1_000, 60)), APPLIED, "silver", 60)],
    "yearly to monthly, with a credit line": [
        (0, checkout(360, "gold_year"), APPLIED, "gold_year", 360),
        (90, updated(120, "gold"), APPLIED, "gold", 120),
        (90, invoice((-22_500, 360), (3_000, 120)), APPLIED, "gold", 120),
        (120, invoice((3_000, 150)), APPLIED, "gold", 150)],
    "yearly to monthly, the invoice delivered first": [
        (0, checkout(360, "gold_year"), APPLIED, "gold_year", 360),
        (90, already(invoice((-22_500, 360), (3_000, 120)), updated(120, "gold")), APPLIED, "gold", 120),
        (90, updated(120, "gold"), APPLIED, "gold", 120)],
    "renewal with overage lines": [
        (0, checkout(30), APPLIED, "gold", 30),
        (29, invoice((450, 29)), APPLIED, "gold", 30),                  # collected on its own
        (30, invoice((450, 29), (120, 30), (3_000, 60)), APPLIED, "gold", 60)],
    "failure, then recovery": [
        (0, checkout(30), APPLIED, "gold", 30),
        (30, updated(60), APPLIED, "gold", 60),
        (31, invoice((3_000, 60), kind="payment_failed"), APPLIED, "starter", 60),
        (31, updated(60, status="past_due"), APPLIED, "starter", 60),
        (34, invoice((3_000, 60)), APPLIED, "gold", 60),
        (34, updated(60), APPLIED, "gold", 60),
        (35, late(31, invoice((3_000, 60), kind="payment_failed")), APPLIED, "gold", 60),
        (35, late(31, updated(60, status="past_due")), APPLIED, "gold", 60)],
    "cancelled at the end of the period": [
        (0, checkout(30), APPLIED, "gold", 30),
        (10, updated(30, cancel=True), APPLIED, "gold", 30),
        (30, deleted(), APPLIED, "starter", 30)],
    "cancelled at once": [
        (0, checkout(30), APPLIED, "gold", 30),
        (10, deleted(), APPLIED, "starter", 30),
        (11, late(9, invoice((3_000, 60))), BillingOutcome.PAID_BUT_ENDED, "starter", 30),
        (11, updated(60), ENDED, "starter", 30)],
    "reactivated by a new checkout": [
        (0, checkout(30), APPLIED, "gold", 30),
        (10, deleted(), APPLIED, "starter", 30),
        (50, checkout(80, "silver", sub="sub_2"), APPLIED, "silver", 80),
        (51, late(10, deleted()), ANOTHER, "silver", 80),
        (80, invoice((1_000, 110), sub="sub_2"), APPLIED, "silver", 110)],
    "reactivated by a bank slip": [
        (0, checkout(30), APPLIED, "gold", 30),
        (10, deleted(), APPLIED, "starter", 30),
        (50, checkout(80, payment="unpaid", status="incomplete", sub="sub_2"), IGNORED, "starter", 30),
        (53, invoice((3_000, 80), sub="sub_2"), ANOTHER, "starter", 30),
        (53, checkout(80, sub="sub_2", kind=LATER), APPLIED, "gold", 80)],
    "a price nobody mapped, beside a plan": [
        (0, checkout(30), APPLIED, "gold", 30),
        (10, checkout(40, "unmapped", sub="sub_2"), UNSOLD, "gold", 30),
        (12, updated(40, "unmapped", sub="sub_2"), ANOTHER, "gold", 30),
        (12, invoice((100, 40), sub="sub_2"), ANOTHER, "gold", 30),
        (30, invoice((3_000, 60)), APPLIED, "gold", 60),
        (35, deleted(), APPLIED, "starter", 60),                        # the real one still ends
        (36, late(10, checkout(40, "unmapped", sub="sub_2")), UNKNOWN, "starter", 40)],
    "a price nobody mapped, after the plan ran out": [
        (0, checkout(30), APPLIED, "gold", 30),
        (45, checkout(75, "unmapped", sub="sub_2"), UNSOLD, "starter", 30)],
    "a price nobody mapped, and no plan": [
        (0, checkout(30, "unmapped"), UNKNOWN, "starter", 30),
        (5, updated(30, "gold"), APPLIED, "gold", 30)],
    "a subscription moved to a price nobody mapped": [
        (0, checkout(30), APPLIED, "gold", 30),
        (12, updated(30, "unmapped"), UNKNOWN, "gold", 30),
        (31, updated(60, "unmapped", status="unpaid"), UNKNOWN, "starter", 60)],
    "another customer id, then a renewal": [
        (0, checkout(30), APPLIED, "gold", 30),
        (30, deleted(), APPLIED, "starter", 30),
        (40, of("cus_2", checkout(70, "silver", sub="sub_2")), APPLIED, "silver", 70),
        (70, of("cus_2", updated(100, "silver", sub="sub_2")), APPLIED, "silver", 100),
        (70, of("cus_2", invoice((1_000, 100), sub="sub_2")), APPLIED, "silver", 100),
        (71, late(30, deleted()), NOBODY, "silver", 100)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_customer_lifecycle(monkeypatch, path):
    sdk = ModuleType("stripe")
    sdk.Webhook = SimpleNamespace(construct_event=lambda body, signature, secret: None)
    monkeypatch.setitem(sys.modules, "stripe", sdk)
    store, seen, truth = InMemorySubscriptionStore(), [], {}
    sdk.Subscription = SimpleNamespace(retrieve=lambda sub_id, **options: truth[sub_id])
    for day, (kind, obj, readable, *happened), *_ in PATHS[path]:
        now = moment(day)
        if readable is not None or not happened:
            happens(truth, kind, obj, readable)
        gateway = StripeBillingGateway(
            api_key="key-1", webhook_secret="secret-1", price_map=PRICES,
            unknown_price_plan_id="starter", billing_page="https://panel.example.com", now=lambda: now)
        body = json.dumps({"type": kind, "created": stamp(*happened or (day,)), "data": {"object": obj}})
        try:
            outcome = await apply_billing_event(
                await gateway.verify_and_parse(body.encode(), "signature"),
                subscriptions=store, plans=PLANS, default_plan_id="starter", gateway=gateway)
        except PaymentProviderError:
            outcome = RAISED
        row = await store.get("acme")
        plan = live_plan_id(row, default_plan_id="starter", now=lambda: now)
        end = (datetime.fromisoformat(row.expires_at) - FIRST).days if row else None
        seen.append((outcome, plan, end))
    assert seen == [(outcome, plan, end) for _, _, outcome, plan, end in PATHS[path]]
