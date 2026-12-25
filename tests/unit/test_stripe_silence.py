"""A payment provider that takes the question and never answers.

Nothing here sleeps. The questions are asked in real threads, and the event loop's clock is a number: once
the provider has fallen silent, whatever the loop would wait for has already gone by.
"""

from __future__ import annotations

import asyncio
import json
import logging
import selectors
import sys
from threading import Event
from types import ModuleType, SimpleNamespace

import pytest

from cogno_meter import (
    BillingOutcome,
    InMemorySubscriptionStore,
    Plan,
    Subscription,
    apply_billing_event,
)
from cogno_meter.stripe_gateway import PaymentProviderError, StripeBillingGateway

PLANS = {"starter": Plan("Starter", 10, 0.0), "gold": Plan("Gold", 1_000, 0.5, 30.0)}
ROW = Subscription("acme", "gold", name="Gold", status="active", monthly_token_limit=1_000,
                   stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
                   expires_at="2030-02-01T00:00:00+00:00")
SESSION = {"mode": "subscription", "payment_status": "paid", "subscription": "sub_1", "customer": "cus_1",
           "client_reference_id": "acme", "currency": "brl", "amount_total": 3_000}


class Silent(ModuleType):
    """A scripted ``stripe``: it answers what is in ``answers``, and to anything else it says nothing."""

    def __init__(self) -> None:
        super().__init__("stripe")
        self.api_key, self.answers, self.asked, self.clock = None, {}, [], 0.0
        self.silent, self.over = Event(), Event()
        self.Webhook = SimpleNamespace(construct_event=lambda *args: None)
        self.Subscription = SimpleNamespace(retrieve=self.retrieve)
        self.checkout = SimpleNamespace(Session=SimpleNamespace(retrieve=self.retrieve))

    def retrieve(self, named, **options):
        self.asked.append((named, options))
        if named in self.answers:
            seconds, answer = self.answers[named]
            self.clock += seconds
            return answer
        self.silent.set()
        self.loop.call_soon_threadsafe(lambda: None)                # it may be waiting already
        self.over.wait(5)
        raise ConnectionError("somebody else's text")               # when nobody listens any more

    def run(self, scene):
        """``scene`` in an event loop with this clock: what it returned, and how long it took."""
        sdk = self

        class Selector(selectors.DefaultSelector):                  # type: ignore[misc, valid-type]
            def select(self, timeout=None):
                if timeout and sdk.silent.is_set():
                    sdk.clock += timeout
                    timeout = 0
                return super().select(timeout)

        class Loop(asyncio.SelectorEventLoop):
            def time(self):
                return sdk.clock

        self.loop = Loop(Selector())
        try:
            return self.loop.run_until_complete(scene), self.clock
        finally:
            self.over.set()
            self.loop.close()


@pytest.fixture
def sdk(monkeypatch):
    module = Silent()
    monkeypatch.setitem(sys.modules, "stripe", module)
    yield module
    module.over.set()


def gateway(key="key-1"):
    return StripeBillingGateway(api_key=key, webhook_secret="secret-1", price_map={"gold": "price_g"},
                                unknown_price_plan_id="starter", billing_page="https://panel.example.com")


async def failure(call):
    with pytest.raises(PaymentProviderError) as caught:
        await call
    return caught.value


ONCE = {"api_key": "key-1", "max_network_retries": 0}


def test_a_provider_that_says_nothing_is_given_ten_seconds_and_asked_once(sdk, caplog):
    exc, seconds = sdk.run(failure(gateway().read_subscription("sub_1")))
    assert seconds == 10.0 and sdk.asked == [("sub_1", ONCE)]
    assert (type(exc), exc.operation, exc.error, exc.code) == (
        PaymentProviderError, "read_subscription", "TimeoutError", "")
    assert exc.__cause__ is None and exc.__context__ is None
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.WARNING, "event=stripe_subscription_unread error=TimeoutError code=")]


def test_the_ten_seconds_are_for_the_whole_call(sdk):
    sdk.answers["cs_1"] = 6, SESSION
    exc, seconds = sdk.run(failure(gateway().verify_checkout("cs_1")))
    assert (exc.operation, exc.error, seconds) == ("verify_checkout", "TimeoutError", 10.0)
    assert sdk.asked == [("cs_1", ONCE), ("sub_1", ONCE)]


@pytest.mark.parametrize("kind,obj,outcome", [
    ("invoice.paid", {"customer": "cus_1", "subscription": "sub_1"}, BillingOutcome.NOT_READ_BACK),
    ("invoice.payment_failed", {"customer": "cus_1", "subscription": "sub_1"}, BillingOutcome.NOT_READ_BACK),
    ("customer.subscription.updated", {"customer": "cus_1", "id": "sub_1"}, BillingOutcome.NOT_READ_BACK),
    ("checkout.session.completed", {**SESSION, "subscription": "sub_2"}, BillingOutcome.UNKNOWN_PURCHASE),
    ("checkout.session.completed", {**SESSION, "payment_status": "no_payment_required"}, "TimeoutError")])
def test_no_webhook_waits_longer_or_passes_for_done(sdk, kind, obj, outcome):
    """The row is as it was, and what the caller sees is one of the answers the event comes again for."""
    store = InMemorySubscriptionStore({"acme": ROW})
    body = json.dumps({"type": kind, "created": 1_893_456_000, "data": {"object": obj}}).encode()

    async def receive():
        try:
            event = await gateway().verify_and_parse(body, "signature")
        except PaymentProviderError as exc:
            return exc.error
        return await apply_billing_event(event, subscriptions=store, plans=PLANS,
                                         default_plan_id="starter", gateway=gateway())

    said, seconds = sdk.run(receive())
    assert said == outcome and not (isinstance(said, BillingOutcome) and (said.ok or said.written))
    assert (seconds, len(sdk.asked)) == (10.0, 1)
    assert store._by_tenant == {"acme": ROW}


def test_the_rest_of_the_process_goes_on(sdk):
    async def scene():
        question = asyncio.ensure_future(failure(gateway().read_subscription("sub_1")))
        beats = 0
        while not question.done():
            await asyncio.sleep(1)
            beats += 1
        return beats

    beats, _ = sdk.run(scene())
    assert beats >= 10


def test_each_question_carries_the_key_of_its_own_gateway(sdk):
    """Two gateways ask at the same time, and the SDK keeps ONE key."""
    sub = {"status": "active", "items": {"data": [{"price": {"id": "price_g"}}]}}
    sdk.answers = {"cs_1": (0, SESSION), "cs_2": (0, SESSION), "sub_1": (0, sub)}

    async def scene():
        await asyncio.gather(gateway("key-1").verify_checkout("cs_1"), gateway("key-2").verify_checkout("cs_2"))

    sdk.run(scene())
    assert sorted((named, options["api_key"]) for named, options in sdk.asked) == [
        ("cs_1", "key-1"), ("cs_2", "key-2"), ("sub_1", "key-1"), ("sub_1", "key-2")]
