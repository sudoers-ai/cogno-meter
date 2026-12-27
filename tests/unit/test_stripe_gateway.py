"""The Stripe adapter: what reaches the SDK, and what its answers become.

The SDK is a scripted module: no network, no key, and the suite passes without the extra installed.
A wrong unit here bills a hundred times the right amount, so the wire format is pinned as sent.
"""

from __future__ import annotations

import json
import logging
import pickle
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from random import Random
from types import ModuleType, SimpleNamespace

import pytest

from cogno_meter import (
    EVENT_CHECKOUT_COMPLETED,
    EVENT_IGNORED,
    EVENT_INVOICE_PAID,
    EVENT_PAYMENT_FAILED,
    EVENT_SUBSCRIPTION_DELETED,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
    BillingGateway,
    InMemorySubscriptionStore,
    Plan,
    apply_billing_event,
)
from cogno_meter.stripe_gateway import (
    MINOR_UNIT_DIGITS,
    IdempotencyError,
    PaymentProviderError,
    StripeBillingGateway,
    major_units,
    minor_units,
)

PAGE = "https://panel.example.com/billing"
END, END_ISO = 1_900_000_000, "2030-03-17T17:46:40+00:00"
SAID, SAID_ISO = 1_893_456_000, "2030-01-01T00:00:00+00:00"        # an event's own time
NOW, NOW_ISO = datetime(2030, 1, 2, 3, 4, 5, 678, timezone.utc), "2030-01-02T03:04:05+00:00"
SECRET = "No such customer: someone@example.com"


class Sdk(ModuleType):
    """A scripted ``stripe``. ``calls`` keeps ``(name, args, kwargs, the key in force)``."""

    def __init__(self):
        super().__init__("stripe")
        self.api_key = None
        self.calls: list = []
        self.answers: dict = {}
        self.checkout = SimpleNamespace(Session=self._resource("checkout"))
        self.billing_portal = SimpleNamespace(Session=self._resource("portal"))
        self.Subscription = self._resource("subscription")
        self.InvoiceItem = self._resource("invoice_item")
        self.Webhook = SimpleNamespace(construct_event=self._call("webhook"))

    def _call(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs, self.api_key))
            answer = self.answers.get(name)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return call

    def _resource(self, name):
        return SimpleNamespace(create=self._call(f"{name}.create"),
                               retrieve=self._call(f"{name}.retrieve"))


@pytest.fixture
def sdk(monkeypatch):
    module = Sdk()
    monkeypatch.setitem(sys.modules, "stripe", module)
    return module


def gateway(**kw):
    settings = {"api_key": "key-1", "webhook_secret": "secret-1",
                "price_map": {"gold": "price_gold", "silver": "price_silver", "free": ""},
                "unknown_price_plan_id": "starter", "billing_page": PAGE,
                "now": lambda: NOW}
    settings.update(kw)
    return StripeBillingGateway(**settings)


def subscription(price="price_gold", unit_amount=3000, **kw):
    item = {"price": {"id": price, "unit_amount": unit_amount}}
    item.update(kw.pop("item", {}))
    return {"items": {"data": [item]}, "status": "active", **kw}


# ── configuration: all of it given, none of it guessed ────────────────────────────────────

def test_it_is_a_billing_gateway():
    assert isinstance(gateway(), BillingGateway)


@pytest.mark.parametrize("missing", ["api_key", "webhook_secret", "price_map",
                                     "unknown_price_plan_id", "billing_page"])
def test_no_setting_has_a_default(missing):
    settings = {"api_key": "k", "webhook_secret": "s", "price_map": {},
                "unknown_price_plan_id": "p", "billing_page": PAGE}
    del settings[missing]
    with pytest.raises(TypeError, match=missing):
        StripeBillingGateway(**settings)


@pytest.mark.asyncio
async def test_the_environment_is_never_read(sdk, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "from-the-environment")
    with pytest.raises(RuntimeError, match="^the Stripe secret key is not configured$"):
        await gateway(api_key="").create_portal("cus_1")
    assert sdk.calls == []


@pytest.mark.asyncio
async def test_a_rotated_key_and_a_moved_page_are_read_on_every_call(sdk):
    sdk.answers["portal.create"] = SimpleNamespace(url="https://portal.example.com")
    keys, pages = iter(["key-1", "key-2"]), iter(["https://a.example.com", "https://b.example.com"])
    gw = gateway(api_key=lambda: next(keys), billing_page=lambda: next(pages))
    await gw.create_portal("cus_1")
    await gw.create_portal("cus_1")
    assert [(key, kw["return_url"]) for _, _, kw, key in sdk.calls] == [
        ("key-1", "https://a.example.com"), ("key-2", "https://b.example.com")]


@pytest.mark.asyncio
async def test_without_the_sdk_the_error_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "stripe", None)
    with pytest.raises(RuntimeError, match=r"^Stripe SDK not installed — pip install 'cogno-meter\[stripe\]'$"):
        await gateway().create_portal("cus_1")


# ── opening a checkout and the portal ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_checkout_sends_the_plans_price_and_returns_to_the_page(sdk):
    sdk.answers["checkout.create"] = SimpleNamespace(url="https://pay.example.com")
    assert await gateway().create_checkout("acme", "gold") == "https://pay.example.com"
    (_, args, kwargs, key), = sdk.calls
    assert args == () and key == "key-1"
    assert kwargs == {
        "client_reference_id": "acme", "mode": "subscription",
        "line_items": [{"price": "price_gold", "quantity": 1}],
        "success_url": PAGE + "?success=true&session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": PAGE + "?canceled=true"}


@pytest.mark.asyncio
async def test_a_known_customer_is_reused(sdk):
    sdk.answers["checkout.create"] = SimpleNamespace(url="u")
    await gateway().create_checkout("acme", "gold", customer_id="cus_1")
    assert sdk.calls[0][2]["customer"] == "cus_1"


@pytest.mark.asyncio
async def test_one_checkout_asks_for_the_page_once(sdk):
    """Success and cancel must return to the same place even while the address is changing."""
    sdk.answers["checkout.create"] = SimpleNamespace(url="u")
    pages = iter(["https://a.example.com", "https://b.example.com"])
    await gateway(billing_page=lambda: next(pages)).create_checkout("acme", "gold")
    kwargs = sdk.calls[0][2]
    assert kwargs["success_url"].startswith("https://a.") and kwargs["cancel_url"].startswith("https://a.")


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "platinum"])
async def test_a_plan_with_no_price_cannot_be_bought(sdk, plan):
    with pytest.raises(RuntimeError, match=f"no Stripe price is configured for plan '{plan}'"):
        await gateway().create_checkout("acme", plan)
    assert sdk.calls == []


@pytest.mark.asyncio
async def test_the_portal_opens_for_the_customer(sdk):
    sdk.answers["portal.create"] = SimpleNamespace(url="https://portal.example.com")
    assert await gateway().create_portal("cus_1") == "https://portal.example.com"
    assert sdk.calls[0][2] == {"customer": "cus_1", "return_url": PAGE}


# ── the call that moves money ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("major,minor", [
    (10.0, 1000), (8.07, 807), (0.105, 11), (12.34, 1234), (0, 0), (1.005, 101)])
def test_major_to_minor_units_rounds_and_never_truncates(major, minor):
    sent = minor_units(major)
    assert sent == minor and isinstance(sent, int)


@pytest.mark.parametrize("minor,major", [
    (1250, 12.5), (7990, 79.9), ("1250", 12.5), (None, 0.0), ("bad", 0.0), ([1], 0.0),
    (float("nan"), 0.0), (float("inf"), 0.0), (10 ** 400, 0.0)],
    ids=["int", "round", "text", "none", "word", "list", "nan", "infinity", "too long"])
def test_minor_to_major_units_answers_zero_for_what_is_not_an_amount(minor, major):
    assert major_units(minor) == major


@pytest.mark.asyncio
async def test_an_invoice_item_is_sent_in_minor_units_with_its_key(sdk):
    sdk.answers["invoice_item.create"] = SimpleNamespace(id="ii_1")
    item = await gateway().create_invoice_item(
        "cus_1", amount=8.07, currency="BRL", description="extra usage", idempotency_key="k:2030-05")
    assert item == "ii_1"
    assert sdk.calls[0][2] == {"customer": "cus_1", "amount": 807, "currency": "brl",
                               "description": "extra usage", "idempotency_key": "k:2030-05"}


@pytest.mark.asyncio
async def test_a_missing_key_is_left_out_not_sent_blank(sdk):
    """A blank key would be the SAME key for every charge."""
    for answer in (SimpleNamespace(), SimpleNamespace(id=None)):
        sdk.answers["invoice_item.create"] = answer
        item = await gateway().create_invoice_item("cus_1", amount=1.0, currency="usd", description="x")
        assert item == "" and "idempotency_key" not in sdk.calls[-1][2]


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["jpy", "KRW", " clp ", "KWD", "CLF"])
async def test_a_currency_whose_smallest_unit_is_not_a_hundredth_is_refused(sdk, currency):
    """Converted like the others, 500 yen would be charged as 50 000."""
    with pytest.raises(ValueError, match=f"^currency '{currency.strip().upper()}' has [034] decimals; "
                       "only two-decimal currencies can be converted and charged here$"):
        await gateway().create_invoice_item("cus_1", amount=500, currency=currency, description="x")
    assert sdk.calls == []


def test_the_table_of_currencies_holds_only_the_exceptions():
    assert set(MINOR_UNIT_DIGITS.values()) == {0, 3, 4}
    assert all(len(code) == 3 and code.isupper() for code in MINOR_UNIT_DIGITS)
    assert not {"BRL", "USD", "EUR", "GBP", "MXN"} & set(MINOR_UNIT_DIGITS)


@pytest.mark.asyncio
@pytest.mark.parametrize("currency,amount", [("jpy", 0.0), ("kwd", 0.0), ("brl", 24.9), (None, 24.9)])
async def test_an_amount_that_cannot_be_converted_is_left_out_of_the_event(
        sdk, caplog, currency, amount):
    """The payment is real, so the event stands; it says "no amount" and not a wrong one."""
    sdk.answers["checkout.retrieve"] = {**PAID, "currency": currency}
    bought = subscription(unit_amount=2490)
    bought["items"]["data"][0]["price"]["currency"] = currency
    sdk.answers["subscription.retrieve"] = bought
    events = [await gateway().verify_checkout("cs_1"),
              await parse("checkout.session.completed", {**PAID, "currency": currency}),
              await parse("invoice.paid", {"amount_paid": 2490, "currency": currency}),
              await parse("customer.subscription.updated", bought)]
    assert [event.amount_charged for event in events] == [amount] * 4
    said = f"event=stripe_currency_unsupported currency={str(currency).upper()} — the amount is not recorded"
    assert set(caplog.messages) == ({said} if amount == 0.0 else set())


# ── a refusal carries a class and a code, never the provider's words ──────────────────────

def provider_error(name="InvalidRequestError", code="resource_missing"):
    exc = type(name, (Exception,), {})(SECRET)
    exc.code = code
    return exc


CALLS = {
    "checkout.create": lambda gw: gw.create_checkout("acme", "gold"),
    "portal.create": lambda gw: gw.create_portal("cus_1"),
    "checkout.retrieve": lambda gw: gw.verify_checkout("cs_1"),
    "invoice_item.create": lambda gw: gw.create_invoice_item(
        "cus_1", amount=1.0, currency="usd", description="x"),
    "webhook": lambda gw: gw.verify_and_parse(b"{}", "bad"),
}
OPERATIONS = {"checkout.create": "create_checkout", "portal.create": "create_portal",
              "checkout.retrieve": "verify_checkout", "invoice_item.create": "create_invoice_item",
              "webhook": "verify_webhook"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CALLS)
async def test_no_call_lets_the_providers_text_out(sdk, caplog, name):
    caplog.set_level(logging.DEBUG, logger="cogno_meter")
    sdk.answers[name] = provider_error()
    with pytest.raises(PaymentProviderError) as caught:
        await CALLS[name](gateway())
    exc = caught.value
    assert type(exc) is PaymentProviderError        # and not the one that must never be retried
    assert (exc.error, exc.code) == ("InvalidRequestError", "resource_missing")
    assert str(exc) == f"{OPERATIONS[name]} failed: InvalidRequestError (resource_missing)"
    assert exc.__cause__ is None and exc.__context__ is None        # nothing chained to print
    assert "someone@example.com" not in repr(exc) + str(exc) + caplog.text


@pytest.mark.asyncio
async def test_the_second_read_of_a_checkout_is_covered_too(sdk):
    sdk.answers["checkout.retrieve"] = {"payment_status": "paid", "mode": "subscription",
                                        "subscription": "sub_1"}
    sdk.answers["subscription.retrieve"] = provider_error()
    with pytest.raises(PaymentProviderError, match="verify_checkout failed: InvalidRequestError"):
        await gateway().verify_checkout("cs_1")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, 404, SECRET, "a" * 65, ""])
async def test_a_code_that_is_not_a_token_is_dropped(sdk, code):
    sdk.answers["portal.create"] = provider_error(code=code)
    with pytest.raises(PaymentProviderError) as caught:
        await gateway().create_portal("cus_1")
    assert caught.value.code == "" and str(caught.value) == "create_portal failed: InvalidRequestError"


@pytest.mark.asyncio
async def test_a_reused_idempotency_key_is_told_apart_by_type_and_by_class_name(sdk):
    """The charge was already sent: a caller that retried it as an outage would never stop."""
    sdk.answers["invoice_item.create"] = provider_error("IdempotencyError", None)
    with pytest.raises(IdempotencyError) as caught:
        await gateway().create_invoice_item("cus_1", amount=1.0, currency="usd", description="x",
                                            idempotency_key="k")
    assert type(caught.value).__name__ == "IdempotencyError"
    assert isinstance(caught.value, PaymentProviderError)


def test_the_error_survives_a_process_boundary():
    copy = pickle.loads(pickle.dumps(PaymentProviderError("create_portal", "APIError", "x")))
    assert (copy.operation, copy.error, copy.code) == ("create_portal", "APIError", "x")
    assert str(PaymentProviderError("create_portal", "APIError")) == "create_portal failed: APIError"


# ── confirming a checkout ─────────────────────────────────────────────────────────────────

PAID = {"payment_status": "paid", "mode": "subscription", "subscription": "sub_1",
        "client_reference_id": "acme", "customer": "cus_1", "amount_total": 2490}
FREE = {**PAID, "payment_status": "no_payment_required", "amount_total": 0}
STOPPED = ["past_due", "unpaid", "paused", "a_word_added_later", None, ["active"]]
OWING = ["incomplete", *STOPPED]
OVER = ["canceled", "incomplete_expired"]


def refused(error, code="", operation="read_subscription"):
    return f"event=stripe_webhook_refused operation={operation} error={error} code={code}"


def ignored(reason):
    return f"event=stripe_checkout_ignored reason={reason}"


@pytest.mark.asyncio
async def test_a_paid_checkout_becomes_an_event(sdk):
    sdk.answers["checkout.retrieve"] = PAID
    sdk.answers["subscription.retrieve"] = subscription(current_period_end=END)
    assert await gateway().verify_checkout("cs_1") == BillingEvent(
        EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_1",
        stripe_subscription_id="sub_1", plan_id="gold", status="active", expires_at=END_ISO,
        amount_charged=24.9, occurred_at=NOW_ISO)
    assert [call[:2] for call in sdk.calls] == [("checkout.retrieve", ("cs_1",)),
                                                ("subscription.retrieve", ("sub_1",))]


@pytest.mark.asyncio
async def test_the_period_and_the_price_have_a_second_place_to_be_read(sdk):
    """Newer API versions keep the period on the item; a session may carry no total."""
    sdk.answers["checkout.retrieve"] = {"payment_status": "paid", "mode": "subscription",
                                        "subscription": "sub_1"}
    sdk.answers["subscription.retrieve"] = subscription(item={"current_period_end": END})
    event = await gateway().verify_checkout("cs_1")
    assert (event.expires_at, event.amount_charged) == (END_ISO, 30.0)
    assert (event.tenant_id, event.customer_id) == ("", "")
    sdk.answers["subscription.retrieve"] = subscription(current_period_end="soon")
    assert (await gateway().verify_checkout("cs_1")).expires_at == ""


@pytest.mark.asyncio
async def test_without_a_clock_of_its_own_it_reads_the_real_one(sdk):
    sdk.answers["checkout.retrieve"] = PAID
    sdk.answers["subscription.retrieve"] = subscription()
    before = datetime.now(timezone.utc).replace(microsecond=0)
    said = datetime.fromisoformat((await gateway(now=None).verify_checkout("cs_1")).occurred_at)
    assert before <= said <= datetime.now(timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [
    {**PAID, "payment_status": "unpaid"}, {**PAID, "payment_status": None},
    {**PAID, "subscription": None}, {**PAID, "mode": "payment"}, {**FREE, "mode": "payment"},
    {**FREE, "mode": "setup"}, {**FREE, "subscription": None}, {}])
async def test_a_checkout_with_money_owed_or_no_subscription_applies_nothing(sdk, caplog, session):
    caplog.set_level(logging.INFO, logger="cogno_meter")
    sdk.answers["checkout.retrieve"] = session
    sdk.answers["subscription.retrieve"] = subscription()
    for options in ({}, {"accept_unpaid_checkout": True}):          # that one is for the webhook
        sdk.calls.clear()
        assert await gateway(**options).verify_checkout("cs_1") == BillingEvent(EVENT_IGNORED)
        assert len(sdk.calls) == 1
    sold = session.get("mode") == "subscription" and session["subscription"]
    assert caplog.messages == [ignored("not_paid" if sold else "not_a_subscription")] * 2


@pytest.mark.asyncio
async def test_a_paid_price_nobody_mapped_is_recorded_and_said(sdk, caplog):
    sdk.answers["checkout.retrieve"] = PAID
    sdk.answers["subscription.retrieve"] = subscription(price="price_retired")
    event = await gateway().verify_checkout("cs_1")
    assert (event.plan_id, event.price_known) == ("starter", False)
    assert "event=stripe_price_unmapped" in caplog.text and "price_retired" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", OWING + OVER)
async def test_a_checkout_counts_while_its_subscription_is_live(sdk, status):
    sdk.answers["checkout.retrieve"] = PAID
    sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=END)
    assert await gateway().verify_checkout("cs_1") == BillingEvent(EVENT_IGNORED)
    unsafe = await gateway(trust_event_status=False).verify_checkout("cs_1")
    assert (unsafe.type, unsafe.status) == (EVENT_CHECKOUT_COMPLETED, "active")


async def parse(kind, obj, **kw):
    payload = json.dumps({"type": kind, "created": SAID, "data": {"object": obj}}).encode()
    return await gateway(**kw).verify_and_parse(payload, "signature")


async def both_ways(sdk, session, **options):
    """The same finished checkout, confirmed by the browser's return and told by the webhook."""
    sdk.answers["checkout.retrieve"] = session
    return [await gateway(**options).verify_checkout("cs_1"),
            await parse("checkout.session.completed", session, **options)]


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [PAID, FREE], ids=["paid", "nothing to pay"])
@pytest.mark.parametrize("status", ["trialing", "active"])
async def test_a_live_subscription_with_nothing_owed_gives_the_plan(sdk, session, status):
    """A free trial and a discount of the whole price are subscriptions, though no money moved."""
    sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=END)
    for event in await both_ways(sdk, session):
        assert (event.type, event.plan_id, event.status, event.expires_at, event.price_known) == (
            EVENT_CHECKOUT_COMPLETED, "gold", "active", END_ISO, True)
        assert (event.tenant_id, event.stripe_subscription_id) == ("acme", "sub_1")


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"trust_event_status": False}])
async def test_with_nothing_paid_only_a_live_subscription_gives_the_plan(sdk, caplog, options):
    """Whatever ``trust_event_status`` says: the subscription is all there is to go by."""
    caplog.set_level(logging.INFO, logger="cogno_meter")
    for status in OVER:
        sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=END)
        assert await both_ways(sdk, FREE, **options) == [BillingEvent(EVENT_IGNORED)] * 2
    assert caplog.messages == [ignored("subscription_not_live")] * 4
    for status in STOPPED:
        sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=END)
        browser, webhook = await both_ways(sdk, FREE, **options)
        assert browser == BillingEvent(EVENT_IGNORED)
        assert (webhook.status, webhook.expires_at) == ("past_due", END_ISO)


@pytest.mark.asyncio
async def test_a_checkout_with_nothing_paid_and_no_answer_is_asked_to_come_again(sdk, caplog):
    """It cannot be known to be live, and "ignored" would lose the customer's trial for good."""
    sdk.answers["subscription.retrieve"] = provider_error("APIConnectionError")
    with pytest.raises(PaymentProviderError, match="read_subscription failed: APIConnectionError"):
        await parse("checkout.session.completed", FREE)
    assert caplog.messages == [refused("APIConnectionError", "resource_missing")]


@pytest.mark.asyncio
@pytest.mark.parametrize("unread,error", [
    ({"status": "active"}, "KeyError"), ({"status": "active", "items": {"data": []}}, "IndexError"),
    ({"status": "active", "items": {"data": [{}]}}, "KeyError")])
async def test_a_live_subscription_whose_price_cannot_be_read_says_so(sdk, caplog, unread, error):
    sdk.answers["subscription.retrieve"] = unread
    for event in await both_ways(sdk, PAID):
        assert (event.type, event.plan_id, event.price_known, event.amount_charged) == (
            EVENT_CHECKOUT_COMPLETED, "starter", False, 24.9)
    # a plan with no price is not the plan of a price that could not be read
    for event in await both_ways(sdk, PAID, price_map={"gold": "price_gold", "free": None}):
        assert (event.plan_id, event.price_known) == ("starter", False)
    # one cause, named once each time
    assert caplog.messages == [f"event=stripe_plan_unresolved error={error}"] * 4


# ── webhooks ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_signature_is_checked_over_the_body_as_it_was_received(sdk):
    """Stripe signs the bytes. A body parsed and written again is a different one, and an extra
    argument is how the age check gets switched off."""
    body = b'{ "type":"invoice.payment_failed",\n  "data":{"object":{"customer":"cus_\\u0031"}} }'
    event = await gateway().verify_and_parse(body, "signature")
    assert sdk.calls == [("webhook", (body, "signature", "secret-1"), {}, "key-1")]
    assert (event.type, event.customer_id) == (EVENT_PAYMENT_FAILED, "cus_1")


@pytest.mark.asyncio
async def test_nothing_is_read_from_a_body_whose_signature_failed(sdk, caplog):
    sdk.answers["webhook"] = provider_error("SignatureVerificationError", code=SECRET)
    with pytest.raises(PaymentProviderError, match="verify_webhook failed"):
        await gateway().verify_and_parse(b"not even json", "signature")
    assert [call[0] for call in sdk.calls] == ["webhook"]           # and nothing was read back
    assert caplog.messages == [refused("SignatureVerificationError", operation="verify_webhook")]


@pytest.mark.asyncio
@pytest.mark.parametrize("settings,body,error", [
    ({"webhook_secret": ""}, b"{}", "RuntimeError"), ({"webhook_secret": " "}, b"{}", "RuntimeError"),
    ({"webhook_secret": "\t\n"}, b"{}", "RuntimeError"), ({"api_key": ""}, b"{}", "RuntimeError"),
    ({}, SECRET.encode(), "JSONDecodeError")],
    ids=["no secret", "a space", "a tab and a line break", "no key", "not json"])
async def test_every_event_that_is_not_answered_leaves_a_trace(sdk, caplog, settings, body, error):
    """The provider gives up after a few days, and this line is then all there is. The class is
    enough to act on; the text can be somebody else's."""
    with pytest.raises((RuntimeError, ValueError)) as caught:
        await gateway(**settings).verify_and_parse(body, "signature")
    assert type(caught.value).__name__ == error
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", refused(error, operation="read_webhook"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", " ", "\t\n", None],
                         ids=["empty", "a space", "a tab and a line break", "not given"])
async def test_without_a_webhook_secret_nothing_is_accepted(sdk, blank):
    with pytest.raises(RuntimeError, match="^the Stripe webhook secret is not configured$"):
        await parse("invoice.payment_failed", {}, webhook_secret=blank)
    assert sdk.calls == []


@pytest.mark.asyncio
async def test_a_completed_checkout_reads_its_plan_and_its_period_back(sdk):
    sdk.answers["subscription.retrieve"] = subscription(
        price="price_silver", item={"current_period_end": END})
    assert await parse("checkout.session.completed", {**PAID, "amount_total": 999}) == BillingEvent(
        EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_1",
        stripe_subscription_id="sub_1", plan_id="silver", status="active", expires_at=END_ISO,
        amount_charged=9.99, occurred_at=SAID_ISO, read_at=NOW_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("session,reason", [
    ({**PAID, "payment_status": "unpaid"}, "not_paid"),
    ({**PAID, "payment_status": "a_word_added_later"}, "not_paid"),
    ({**PAID, "mode": "payment"}, "not_a_subscription"),
    ({**FREE, "mode": "payment"}, "not_a_subscription"),
    ({**PAID, "subscription": None}, "not_a_subscription"),
    ({}, "not_a_subscription")])
async def test_a_checkout_completes_without_being_paid_or_being_a_subscription(
        sdk, caplog, session, reason):
    caplog.set_level(logging.INFO, logger="cogno_meter")
    assert await parse("checkout.session.completed", session) == BillingEvent(EVENT_IGNORED)
    assert [call[0] for call in sdk.calls] == ["webhook"]
    assert caplog.messages == [ignored(reason)]


SETTLED = ["checkout.session.completed", "checkout.session.async_payment_succeeded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", SETTLED)
@pytest.mark.parametrize("status", OVER)
async def test_a_checkout_delivered_after_its_subscription_ended_gives_nothing(sdk, kind, status):
    sdk.answers["subscription.retrieve"] = subscription(status=status)
    assert await parse(kind, PAID) == BillingEvent(EVENT_IGNORED)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", SETTLED)
@pytest.mark.parametrize("status", STOPPED)
async def test_a_checkout_delivered_after_its_subscription_stopped_says_that_it_owes(sdk, kind, status):
    """No service comes of it. But only a checkout says whose the subscription is: with nothing on
    record, the payment that ends the debt would find nobody."""
    sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=END)
    event = await parse(kind, PAID)
    assert (event.type, event.status, event.plan_id, event.expires_at, event.read_at) == (
        EVENT_CHECKOUT_COMPLETED, "past_due", "gold", END_ISO, NOW_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,session", [(SETTLED[1], PAID), (SETTLED[0], PAID), (SETTLED[0], FREE),
                                          (SETTLED[1], {**PAID, "payment_status": "unpaid"})])
async def test_a_payment_that_cleared_before_its_subscription_is_asked_to_come_again(
        sdk, caplog, kind, session):
    """The two are updated one after the other. "Ignored" would be the last word on this customer."""
    caplog.set_level(logging.INFO, logger="cogno_meter")
    sdk.answers["subscription.retrieve"] = subscription(status="incomplete", current_period_end=END)
    with pytest.raises(PaymentProviderError) as caught:
        await parse(kind, session)
    assert str(caught.value) == "read_subscription failed: SubscriptionNotLive (incomplete)"
    assert caplog.messages == [refused("SubscriptionNotLive", "incomplete")]
    sdk.answers["subscription.retrieve"] = subscription(current_period_end=END)
    assert (await parse(kind, session)).status == "active"          # the same event, sent again


@pytest.mark.asyncio
@pytest.mark.parametrize("status", OWING + OVER)
async def test_a_checkout_nobody_paid_waits_for_nothing(sdk, caplog, status):
    """The unsafe option gives a plan before the money, and only while the subscription is live."""
    caplog.set_level(logging.INFO, logger="cogno_meter")
    sdk.answers["subscription.retrieve"] = subscription(status=status)
    unpaid = {**PAID, "payment_status": "unpaid"}
    event = await parse("checkout.session.completed", unpaid, accept_unpaid_checkout=True)
    assert event == BillingEvent(EVENT_IGNORED)
    assert caplog.messages == [ignored("subscription_not_live")]


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["paid", "unpaid"])
async def test_a_payment_that_clears_days_later_is_a_paid_checkout(sdk, word):
    """The event itself says it was paid, so the word on the session is not asked."""
    sdk.answers["subscription.retrieve"] = subscription(current_period_end=END)
    later = await parse("checkout.session.async_payment_succeeded", {**PAID, "payment_status": word})
    assert later == await parse("checkout.session.completed", PAID)
    assert (later.type, later.plan_id, later.expires_at) == (EVENT_CHECKOUT_COMPLETED, "gold", END_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("sold", [{"mode": "payment"}, {"mode": "payment", "subscription": None},
                                  {"subscription": None}])
async def test_a_one_off_sale_paid_days_later_gives_no_plan(sdk, sold):
    event = await parse("checkout.session.async_payment_succeeded", {**PAID, **sold})
    assert event == BillingEvent(EVENT_IGNORED) and len(sdk.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"accept_unpaid_checkout": True}])
async def test_a_payment_that_never_clears_gives_nothing(sdk, caplog, options):
    caplog.set_level(logging.INFO, logger="cogno_meter")
    event = await parse("checkout.session.async_payment_failed", PAID, **options)
    assert event == BillingEvent(EVENT_IGNORED) and len(sdk.calls) == 1
    assert caplog.messages == [ignored("payment_failed")]


@pytest.mark.asyncio
async def test_the_unsafe_option_takes_a_completed_checkout_at_its_word(sdk, caplog):
    sdk.answers["subscription.retrieve"] = subscription(price="price_silver")
    unpaid = {**PAID, "payment_status": "unpaid", "mode": "payment"}
    event = await parse("checkout.session.completed", unpaid, accept_unpaid_checkout=True)
    assert (event.type, event.plan_id, event.status) == (EVENT_CHECKOUT_COMPLETED, "silver", "active")
    sdk.calls.clear()
    event = await parse("checkout.session.completed", {"customer": None}, accept_unpaid_checkout=True)
    assert event == BillingEvent(EVENT_CHECKOUT_COMPLETED, plan_id="starter", status="active",
                                 occurred_at=SAID_ISO, price_known=False)
    assert caplog.messages == []
    assert [call[0] for call in sdk.calls] == ["webhook"]           # nothing to read back
    sdk.answers["subscription.retrieve"] = subscription(status="canceled", current_period_end=END)
    event = await parse("checkout.session.completed", FREE, accept_unpaid_checkout=True,
                        trust_event_status=False)
    assert (event.plan_id, event.expires_at) == ("gold", "")        # nothing at all is asked


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["false", "", 0, None])
async def test_only_the_literal_boolean_undoes_a_check(sdk, word):
    options = {"accept_unpaid_checkout": word or 1, "trust_event_status": word}
    sdk.answers["subscription.retrieve"] = subscription(status="canceled")
    unpaid = {**PAID, "payment_status": "unpaid"}
    assert await both_ways(sdk, PAID, **options) == [BillingEvent(EVENT_IGNORED)] * 2
    sdk.answers["subscription.retrieve"] = subscription()
    assert await both_ways(sdk, unpaid, **options) == [BillingEvent(EVENT_IGNORED)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", SETTLED)
async def test_a_payment_is_never_dropped_because_its_plan_could_not_be_read(sdk, caplog, kind):
    sdk.answers["subscription.retrieve"] = provider_error("APIConnectionError")
    event = await parse(kind, PAID)
    assert (event.type, event.plan_id) == (EVENT_CHECKOUT_COMPLETED, "starter")
    assert (event.price_known, event.expires_at, event.read_at) == (False, "", "")
    assert caplog.messages == ["event=stripe_plan_unresolved error=APIConnectionError"]


@pytest.mark.asyncio
async def test_a_webhooks_price_nobody_mapped_is_said(sdk, caplog):
    sdk.answers["subscription.retrieve"] = subscription(price="price_retired")
    event = await parse("checkout.session.completed", PAID)
    assert (event.plan_id, event.price_known) == ("starter", False)
    assert caplog.messages == ["event=stripe_price_unmapped — a paid price is not in price_map"]


def lines(*ends):
    return {"data": [{"period": {"start": 1, "end": end}} for end in ends]}


def charges(*amounts_and_ends):
    return {"data": [{"amount": amount, "period": {"start": SAID, "end": end}}
                     for amount, end in amounts_and_ends]}


@pytest.mark.asyncio
async def test_a_paid_invoice_carries_the_period_and_the_amount(sdk):
    assert await parse("invoice.paid", {
        "customer": "cus_1", "amount_paid": 8450, "subscription": "sub_1",
        "lines": lines(END)}) == BillingEvent(
            EVENT_INVOICE_PAID, customer_id="cus_1", stripe_subscription_id="sub_1",
            expires_at=END_ISO, amount_charged=84.5, occurred_at=SAID_ISO)
    assert await parse("invoice.paid", {"customer": "cus_1"}) == BillingEvent(
        EVENT_INVOICE_PAID, customer_id="cus_1", occurred_at=SAID_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", [
    (SAID, END), (END, SAID), (SAID, SAID - 5, END, END - 5), (None, END),
    (END - 5, END), (END - 9, END, END - 5)])
async def test_a_renewal_that_also_collects_one_off_items_pays_up_to_the_latest_line(sdk, ends):
    """Stripe lists the one-off items FIRST, with a period that is already over: read alone, the
    first line expires the customer who has just paid."""
    event = await parse("invoice.paid", {"customer": "cus_1", "lines": lines(*ends)})
    assert event.expires_at == END_ISO


YEAR = END + 300 * 86_400


@pytest.mark.asyncio
@pytest.mark.parametrize("invoiced,paid_through", [
    (charges((-20_000, YEAR), (3_000, END)), END_ISO),              # a year swapped for a month
    (charges((3_000, END), (-1, YEAR)), END_ISO),
    (charges((-20_000.0, YEAR), (3_000, END)), END_ISO),
    (charges((0, END)), END_ISO),                                   # a trial's line charges nothing
    (charges((None, END), ("1", END - 5)), END_ISO),                # no figure is not a credit
    (charges((-20_000, YEAR)), ""), (charges((-1, YEAR), (500, SAID)), "")])
async def test_money_given_back_does_not_pay_for_time(sdk, invoiced, paid_through):
    event = await parse("invoice.paid", {"customer": "cus_1", "lines": invoiced})
    assert (event.type, event.expires_at) == (EVENT_INVOICE_PAID, paid_through)


def line(end, amount=500, *, kind="subscription", proration=False, old=False):
    """One line of an invoice, as the newer API versions say what it is, or as the older ones do."""
    period = {"start": SAID, "end": end}
    if old:
        return {"amount": amount, "period": period, "proration": proration,
                "type": "subscription" if kind == "subscription" else "invoiceitem"}
    details = f"{kind}_item_details"
    return {"amount": amount, "period": period,
            "parent": {"type": details, details: {"proration": proration}}}


async def paid_through(*invoiced):
    return (await parse("invoice.paid", {"customer": "cus_1", "lines": {"data": list(invoiced)}})).expires_at


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True])
async def test_an_item_somebody_added_pays_for_no_time(sdk, old):
    """Its period is whatever was typed: a year of support does not make the month a year."""
    added = line(YEAR, kind="invoice", old=old)
    assert await paid_through(added, line(END, old=old)) == END_ISO
    assert await paid_through(line(END, old=old), added) == END_ISO
    assert await paid_through(added) == ""
    # a proration is a piece of the subscription, and it is all an upgrade's own invoice has...
    pieces = [line(END, -100, kind=kind, proration=True, old=old) for kind in ("invoice", "subscription")] + [
        line(END, 300, kind="invoice", proration=True, old=old), added]
    assert await paid_through(*pieces) == END_ISO
    # ...but one left over from the yearly plan does not outlast the month that replaced it
    left_over = line(YEAR, 300, kind="invoice", proration=True, old=old)
    assert await paid_through(left_over, added, line(END, old=old)) == END_ISO
    assert await paid_through(line(YEAR, 300, proration=True, old=old), line(END, old=old)) == END_ISO


@pytest.mark.asyncio
async def test_on_any_invoice_the_date_is_one_of_the_subscriptions_own(sdk):
    """Generated invoices. Every period ends on a day of its own, so the date says which line it is."""
    for seed in range(400):
        rng, old = Random(seed), seed % 2 == 0
        days = iter(rng.sample(range(-300, 4_000), 12))

        def some(most, **what):
            return [line(int(NOW.timestamp()) + next(days) * 86_400, rng.choice((0, 700, -700)),
                         old=old, **what) for _ in range(rng.randint(0, most))]

        own, added = some(2), some(4, kind="invoice")
        pieces = some(2, kind="invoice", proration=True) + ([] if old else some(2, proration=True))
        invoiced = own + added + pieces
        rng.shuffle(invoiced)

        def latest(group):
            ends = [one["period"]["end"] for one in group if one["amount"] >= 0]
            return max((end for end in ends if end > NOW.timestamp()), default=None)

        end = latest(own) or latest(pieces)
        expected = datetime.fromtimestamp(end, timezone.utc).isoformat() if end else ""
        assert await paid_through(*invoiced) == expected, (seed, invoiced)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [
    lines(SAID), lines(int(NOW.timestamp())), lines(None), lines(), {"data": [{}, None]}, {}, None])
async def test_an_invoice_with_no_period_ahead_of_it_moves_no_date(sdk, value):
    event = await parse("invoice.paid", {"customer": "cus_1", "lines": value},
                        now=lambda: NOW.replace(microsecond=0))
    assert (event.type, event.expires_at) == (EVENT_INVOICE_PAID, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["invoice.paid", "invoice.payment_failed"])
@pytest.mark.parametrize("where,named", [
    ({"subscription": "sub_1"}, "sub_1"),
    ({"parent": {"subscription_details": {"subscription": "sub_1"}}}, "sub_1"),
    ({"parent": {"subscription_details": None}}, ""), ({"subscription": None, "parent": None}, "")])
async def test_an_invoice_says_which_subscription_it_bills(sdk, kind, where, named):
    assert (await parse(kind, {"customer": "cus_1", **where})).stripe_subscription_id == named


@pytest.mark.asyncio
async def test_an_updated_subscription_carries_its_new_price(sdk):
    changed = subscription(price="price_silver", unit_amount=1000, id="sub_1", customer="cus_1",
                           current_period_end=END, cancel_at_period_end=True)
    assert await parse("customer.subscription.updated", changed) == BillingEvent(
        EVENT_SUBSCRIPTION_UPDATED, customer_id="cus_1", stripe_subscription_id="sub_1",
        plan_id="silver", status="active", expires_at=END_ISO, cancel_at_period_end=True,
        amount_charged=10.0, occurred_at=SAID_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("words,recorded", [
    (["active", "trialing"], "active"), (OWING, "past_due"), (OVER, "canceled")])
async def test_an_update_writes_what_its_status_says(sdk, words, recorded):
    """Every word for "money is owed" becomes one the budget gate blocks on, an unknown one too."""
    for word in words:
        changed = subscription(status=word, item={"current_period_end": END})
        event = await parse("customer.subscription.updated", changed)
        assert (event.status, event.expires_at) == (recorded, END_ISO)
        unsafe = await parse("customer.subscription.updated", changed, trust_event_status=False)
        assert (unsafe.status, unsafe.expires_at) == ("active", "")
        changed["current_period_end"] = END - 1
        unsafe = await parse("customer.subscription.updated", changed, trust_event_status=False)
        assert unsafe.expires_at == "2030-03-17T17:46:39+00:00"     # only where it used to be


@pytest.mark.asyncio
@pytest.mark.parametrize("obj", [
    {}, subscription(price="price_retired", unit_amount=None), {"items": {"data": [{"price": {}}]}}])
async def test_an_update_with_no_known_price_names_no_plan(sdk, obj):
    """Blank, not the plan for unknown prices: there is a current plan to keep. And a plan that has
    no price ("free") is not the plan of an event that names no price."""
    event = await parse("customer.subscription.updated", obj)
    assert (event.plan_id, event.amount_charged, event.price_known) == ("", 0.0, False)
    assert event.stripe_subscription_id == "" and event.cancel_at_period_end is False


@pytest.mark.asyncio
@pytest.mark.parametrize("created", [None, "soon", [1]])
async def test_an_event_that_does_not_say_when_or_which_says_so_with_a_blank(sdk, created):
    body = json.dumps({"type": "customer.subscription.deleted", "created": created, "data": {"object": {}}})
    assert await gateway().verify_and_parse(body.encode(), "s") == BillingEvent(EVENT_SUBSCRIPTION_DELETED)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,expected", [
    ("invoice.payment_failed", BillingEvent(EVENT_PAYMENT_FAILED, customer_id="cus_1",
                                            occurred_at=SAID_ISO)),
    ("customer.subscription.deleted", BillingEvent(
        EVENT_SUBSCRIPTION_DELETED, customer_id="cus_1", stripe_subscription_id="sub_1",
        occurred_at=SAID_ISO)),
    ("customer.created", BillingEvent(EVENT_IGNORED))])
async def test_the_other_events(sdk, kind, expected):
    assert await parse(kind, {"customer": "cus_1", "id": "sub_1"}) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [float("nan"), float("inf"), -0.01, True, "12.5", Decimal("nan"), None],
                         ids=str)
async def test_no_charge_is_made_of_a_damaged_number(sdk, amount):
    """A negative one would be a credit, and text is a number nobody checked."""
    with pytest.raises(ValueError, match="^amount is not a usable number$"):
        await gateway().create_invoice_item("cus_1", amount=amount, currency="BRL", description="Usage")
    assert sdk.calls == []


# ── what a subscription is now ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_subscription_is_read_back_whole(sdk):
    sdk.answers["subscription.retrieve"] = subscription(
        price="price_silver", unit_amount=1000, customer="cus_1", current_period_end=END,
        cancel_at_period_end=True)
    assert await gateway().read_subscription("sub_1") == BillingEvent(
        EVENT_SUBSCRIPTION_UPDATED, customer_id="cus_1", stripe_subscription_id="sub_1", plan_id="silver",
        status="active", expires_at=END_ISO, cancel_at_period_end=True, amount_charged=10.0,
        read_at=NOW_ISO)
    assert sdk.calls == [("subscription.retrieve", ("sub_1",),
                          {"api_key": "key-1", "max_network_retries": 0}, "key-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"trust_event_status": False}])
@pytest.mark.parametrize("words,said", [
    (["active", "trialing"], "active"), (OWING, "past_due"), (OVER, "canceled")])
async def test_a_status_that_was_asked_for_is_always_the_one_that_was_answered(sdk, options, words, said):
    for word in words:
        sdk.answers["subscription.retrieve"] = subscription(status=word, item={"current_period_end": END})
        now = await gateway(**options).read_subscription("sub_1")
        assert (now.status, now.expires_at) == (said, END_ISO)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{"status": "active"}, subscription(price="price_retired")])
async def test_a_price_read_back_that_nobody_can_name_names_no_plan(sdk, answer):
    sdk.answers["subscription.retrieve"] = answer
    now = await gateway().read_subscription("sub_1")
    assert (now.plan_id, now.price_known, now.status) == ("", False, "active")


@pytest.mark.asyncio
async def test_a_subscription_that_cannot_be_read_is_raised_and_said(sdk, caplog):
    sdk.answers["subscription.retrieve"] = provider_error("RateLimitError", "rate_limit")
    with pytest.raises(PaymentProviderError) as caught:
        await gateway().read_subscription("sub_1")
    assert (caught.value.operation, caught.value.error, caught.value.code) == (
        "read_subscription", "RateLimitError", "rate_limit")
    assert [(r.levelno, r.getMessage(), r.exc_info) for r in caplog.records] == [
        (logging.WARNING, "event=stripe_subscription_unread error=RateLimitError code=rate_limit", None)]


@pytest.mark.asyncio
async def test_a_checkout_told_again_does_not_hide_that_the_customer_is_leaving(sdk):
    sdk.answers["checkout.retrieve"] = PAID
    for leaving in (True, False):
        sdk.answers["subscription.retrieve"] = subscription(cancel_at_period_end=leaving)
        assert (await gateway().verify_checkout("cs_1")).cancel_at_period_end is leaving
        assert (await parse("checkout.session.completed", PAID)).cancel_at_period_end is leaving


@pytest.mark.asyncio
async def test_what_is_read_is_as_old_as_the_question(sdk):
    """Something can change while the provider answers, and is then not in the answer."""
    clock = {"now": NOW}

    def slow(answer):
        def call(*args, **options):
            clock["now"] += timedelta(seconds=30)
            return answer
        return call

    sdk.Subscription = SimpleNamespace(retrieve=slow(subscription(current_period_end=END)))
    sdk.checkout = SimpleNamespace(Session=SimpleNamespace(retrieve=slow(PAID)))
    slow_gateway = gateway(now=lambda: clock["now"])
    assert (await slow_gateway.read_subscription("sub_1")).read_at == NOW_ISO
    clock["now"] = NOW
    assert (await slow_gateway.verify_checkout("cs_1")).occurred_at == NOW_ISO
    clock["now"] = NOW
    body = json.dumps({"type": "checkout.session.completed", "created": SAID, "data": {"object": PAID}})
    event = await slow_gateway.verify_and_parse(body.encode(), "s")
    assert (event.occurred_at, event.read_at) == (SAID_ISO, NOW_ISO)


# ── the two halves together ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_subscriptions_life_delivered_in_the_wrong_order(sdk):
    """Provider events in, the row out: a renewal, a failure and an end, each late or misplaced."""
    store = InMemorySubscriptionStore()

    async def receive(kind, day, obj, status="active", until=END):
        sdk.answers["subscription.retrieve"] = subscription(status=status, current_period_end=until)
        body = json.dumps({"type": kind, "created": SAID + day * 86_400,
                           "data": {"object": {"customer": "cus_1", **obj}}}).encode()
        await apply_billing_event(await gateway().verify_and_parse(body, "s"), subscriptions=store,
                                  default_plan_id="starter", plans={"gold": Plan("Gold", 1_000, 0.5)},
                                  gateway=gateway())
        row = await store.get("acme")
        return row and (row.status, row.stripe_subscription_id, row.expires_at)

    invoice = {"subscription": "sub_1", "lines": lines(SAID, END + 5)}
    assert await receive("invoice.paid", 1, invoice) is None        # before its checkout
    assert await receive("checkout.session.completed", 1, PAID) == ("active", "sub_1", END_ISO)
    paid_up = ("active", "sub_1", "2030-03-17T17:46:45+00:00")
    assert await receive("invoice.paid", 9, invoice, until=END + 5) == paid_up
    assert await receive("invoice.payment_failed", 8, invoice, until=END + 5) == paid_up   # late
    assert await receive("invoice.paid", 10, {"lines": lines(SAID)}) == paid_up            # one-off
    assert await receive("customer.subscription.deleted", 11, {"id": "sub_0"}) == paid_up  # another
    over = ("canceled", "sub_1", paid_up[2])
    assert await receive("customer.subscription.deleted", 12, {"id": "sub_1"}) == over
    assert await receive("invoice.paid", 9, invoice) == over                               # late
    assert await receive("checkout.session.completed", 1, PAID) == over                    # again
    assert await receive("checkout.session.completed", 13, {**PAID, "subscription": "sub_2"}) == (
        "active", "sub_2", END_ISO)
