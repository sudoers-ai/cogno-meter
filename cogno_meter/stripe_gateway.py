"""
cogno_meter.stripe_gateway — the Stripe adapter of :class:`~cogno_meter.billing_events.BillingGateway`.

It talks to Stripe and normalizes what comes back into a
:class:`~cogno_meter.billing_events.BillingEvent`; what the event does to a subscription is
:func:`~cogno_meter.billing_events.apply_billing_event`, which knows no provider.

* **Nothing is configured here.** The keys, the price ids, the plans they stand for and the page
  the browser returns to are constructor arguments with no default. This module reads no
  environment variable.
* **The SDK is optional** — ``pip install "cogno-meter[stripe]"``. Importing this module does not
  need it; the first call does.
* **Stripe's error text stays here.** Its messages can carry a customer id, an e-mail or the
  payload, so a failed call raises :class:`PaymentProviderError` with the SDK's error class and
  code, and nothing else travels with it.
* **Nothing is taken for granted.** A checkout gives a plan when it sold a subscription, nothing is
  owed on it, and that subscription is live at Stripe. Every other event is only the reason to ask:
  :meth:`StripeBillingGateway.read_subscription` is what the row gets. The two keywords that undo that
  are marked UNSAFE in :class:`StripeBillingGateway`.
* **No event is lost in silence.** One that has to come again is raised, and logged first.
* **Two-decimal currencies only.** Amounts are converted between major and minor units at 100:1, so
  one whose smallest unit is not a hundredth (:data:`MINOR_UNIT_DIGITS`) is refused: charged like
  the others, 500 yen would be sent as 50 000.

The SDK is synchronous. What is READ from Stripe is asked in a thread, once and with no retry, and has
:data:`ANSWER_WITHIN` seconds: a provider that says nothing holds neither the event loop nor the event for
longer. The calls that OPEN something (a checkout, the portal, an invoice item) still block the event loop
for as long as the SDK waits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from concurrent.futures import Future
from contextvars import copy_context
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from threading import Thread
from typing import Any, Callable, Mapping, NoReturn, Optional, Union

from cogno_meter._numbers import usable_number
from cogno_meter.billing_events import (
    EVENT_CHECKOUT_COMPLETED,
    EVENT_IGNORED,
    EVENT_INVOICE_PAID,
    EVENT_PAYMENT_FAILED,
    EVENT_SUBSCRIPTION_DELETED,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
)

logger = logging.getLogger("cogno_meter.stripe_gateway")

#: A setting given once, or a function asked on every call — for a key that is rotated or an
#: address that changes while the process runs.
Setting = Union[str, Callable[[], str]]

#: How many seconds Stripe has to answer everything ONE call of this module reads from it. The SDK alone
#: waits 80 for each try, and tries three times.
ANSWER_WITHIN = 10.0

#: Currencies whose smallest unit is NOT one hundredth, and how many decimals each has (ISO 4217;
#: MGA as Stripe counts it). Any code absent from this table is converted at 100 to 1.
MINOR_UNIT_DIGITS: Mapping[str, int] = {
    **dict.fromkeys(("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF",
                     "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"), 0),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
    **dict.fromkeys(("CLF", "UYW"), 4),
}

# Stripe's subscription statuses, in the words :class:`~cogno_meter.subscriptions.Subscription`
# uses. Every other one (``past_due``, ``unpaid``, ``incomplete``, ``paused``, a word added later)
# means money is still owed and becomes ``past_due``. Never ``inactive``: that is the word of a
# customer with no plan to pay, and ``evaluate_budget`` lets it run.
_STATUS = {"active": "active", "trialing": "active",
           "canceled": "canceled", "incomplete_expired": "canceled"}

# The words of a checkout's ``payment_status`` that mean nothing is owed: the second one is a free
# trial, or a discount of the whole price.
_SETTLED = ("paid", "no_payment_required")

# A provider's error code is a short token (``card_declined``). Anything else in that field is not
# a code and does not leave this module.
_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")


class PaymentProviderError(RuntimeError):
    """The payment provider refused a call, or could not be reached, or its answer cannot be used yet.

    ``operation`` is what was being done, ``error`` the class name of the SDK's exception and
    ``code`` its machine code when it has one. Never the provider's message: ``str()`` of this
    error is safe to log and to return to a caller.

    Two are this module's own: ``TimeoutError``, for a question that had no answer within
    :data:`ANSWER_WITHIN`; and ``SubscriptionNotLive``, with ``incomplete`` as its ``code``, for a checkout
    that was settled before its subscription was.
    """

    def __init__(self, operation: str, error: str, code: str = "") -> None:
        super().__init__(operation, error, code)
        self.operation = operation
        self.error = error
        self.code = code

    def __str__(self) -> str:
        return f"{self.operation} failed: {self.error}" + (f" ({self.code})" if self.code else "")


class IdempotencyError(PaymentProviderError):
    """An idempotency key was reused with DIFFERENT parameters: an earlier call already used it.

    The one refusal that must not be handled as "try again later". The charge the key stands for was
    already sent, with the parameters of the first call, and the provider will refuse this one for as
    long as it remembers the key. Named after the SDK's class, so a caller that tells it apart by
    class name does not need the SDK installed.
    """


def _raise_failure(operation: str, exc: Exception) -> NoReturn:
    """Raise our error for the SDK's. Called OUTSIDE the ``except`` block, so the provider's
    exception is not chained and a printed traceback does not show its text either."""
    error = type(exc).__name__
    raw = getattr(exc, "code", None)
    code = raw if isinstance(raw, str) and _CODE_RE.fullmatch(raw) else ""
    kind = IdempotencyError if error == "IdempotencyError" else PaymentProviderError
    raise kind(operation, error, code)


def _ask(operation: str, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return call(*args, **kwargs)
    except Exception as exc:            # noqa: BLE001 — every SDK failure becomes ours
        failure = exc
    _raise_failure(operation, failure)


class _Questions:
    """What one call of the gateway asks Stripe: every answer has to come within :data:`ANSWER_WITHIN`
    seconds of the first question."""

    def __init__(self, api_key: str) -> None:
        # Sent with each question: the SDK's global one may be another gateway's by the time it is used.
        self._options = {"api_key": api_key, "max_network_retries": 0}
        self._until = asyncio.get_running_loop().time() + ANSWER_WITHIN

    async def ask(self, operation: str, retrieve: Callable[..., Any], named: Any) -> Any:
        answer: "Future[Any]" = Future()
        answer.set_running_or_notify_cancel()       # nobody can cancel it: a late answer has a place to go

        def question() -> None:
            try:
                answer.set_result(retrieve(named, **self._options))
            except BaseException as exc:            # noqa: BLE001 — raised where it is awaited
                answer.set_exception(exc)

        try:
            # A thread of its own, and a daemon: one that is never answered takes no place in the pool the
            # rest of the process uses, and does not hold the process when it ends.
            Thread(target=copy_context().run, args=(question,), name="stripe-question", daemon=True).start()
            return await asyncio.wait_for(asyncio.wrap_future(answer),
                                          self._until - asyncio.get_running_loop().time())
        except Exception as exc:                    # noqa: BLE001 — every SDK failure becomes ours
            failure = exc
        _raise_failure(operation, failure)


def _iso(ts: Optional[int]) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else ""


def minor_units(major: float) -> int:
    """Major units (8.07) → Stripe's minor units (807), via ``Decimal``.

    ``int(8.07 * 100)`` is 806: binary floats cannot represent 8.07, so the product lands at
    806.9999… and truncates a cent short. ``Decimal(str(...))`` keeps the decimal value the caller
    meant, and ROUND_HALF_UP matches how money is expected to round (Python's ``round`` breaks ties
    to even, sending half of all half-cents down)."""
    return int(Decimal(str(major)).scaleb(2).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def major_units(minor: object) -> float:
    """A Stripe amount in minor units (1250) → major units (12.5), or ``0.0`` when it is missing or
    not a number — applying the event then falls back to the catalog's price."""
    try:
        if not isinstance(minor, (int, float, str)):
            return 0.0
        return round(int(minor) / 100.0, 2)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _digits(currency: Any) -> int:
    return MINOR_UNIT_DIGITS.get(str(currency).strip().upper(), 2)


def _amount(minor: Any, currency: Any) -> float:
    """What an event says was charged, or ``0.0`` ("no amount") in a currency this module cannot
    convert. The payment is real, so the event is not refused; only its figure is."""
    if _digits(currency) != 2:
        logger.warning("event=stripe_currency_unsupported currency=%s — the amount is not recorded",
                       currency.strip().upper())
        return 0.0
    return major_units(minor)


def _status_word(status: Any) -> str:
    return _STATUS.get(status, "past_due") if isinstance(status, str) else "past_due"


def _invoice_subscription(invoice: Mapping[str, Any]) -> str:
    """The subscription an invoice bills, or ``""`` for a one-off invoice. Newer API versions moved
    it under ``parent``."""
    parent = (invoice.get("parent") or {}).get("subscription_details") or {}
    named = invoice.get("subscription") or parent.get("subscription")
    return named if isinstance(named, str) else ""


def _pays_for_time(line: Mapping[str, Any]) -> Optional[bool]:
    """Does an invoice's line pay for the subscription's time? ``True`` for the line of a period,
    ``False`` for a proration (a piece of one, after a change), ``None`` for a line that does not:

    * an item somebody added to the invoice. Its period is whatever they typed;
    * a line of less than zero, which gives money back. The unused part of a year, after a change to a
      monthly plan, is time the customer no longer has.

    Newer API versions say what a line is under ``parent``, older ones in ``type``."""
    parent = line.get("parent") or {}
    kind = parent.get("type") or line.get("type")
    proration = bool((parent.get(kind) or line).get("proration"))
    if kind in ("invoice_item_details", "invoiceitem") and not proration:
        return None
    amount = line.get("amount")
    return None if isinstance(amount, (int, float)) and amount < 0 else not proration


def _field(obj: Any, key: Any) -> Any:
    # The SDK's objects raise on a missing key, and `.get` is shadowed on some versions of it —
    # index defensively instead.
    try:
        return obj[key]
    except Exception:  # noqa: BLE001
        return None


def _gives_no_plan(session: Any, payment: Any) -> str:
    """Why a finished checkout gives no plan, or ``""``. A one-off sale is a checkout too."""
    if _field(session, "mode") != "subscription" or not _field(session, "subscription"):
        return "not_a_subscription"
    return "" if payment in _SETTLED else "not_paid"


class StripeBillingGateway:
    """:class:`~cogno_meter.billing_events.BillingGateway` over the Stripe SDK.

    ``api_key``
        the secret key, or a function asked before every call (key rotation without a restart).
    ``webhook_secret``
        the endpoint's signing secret; ``""`` when this process receives no webhooks. A blank one,
        spaces included, is no secret: nothing is accepted.
    ``price_map``
        ``{plan_id: Stripe price id}``. A plan with a blank price cannot be bought.
    ``unknown_price_plan_id``
        the plan of a customer who has none and paid a price that ``price_map`` does not name, or
        whose paid subscription could not be read back. Such a payment is real, so it is never
        dropped — and the event says ``price_known=False``, so it is never mistaken for that plan's
        price. For a customer who has a plan it is not used: applying the event writes nothing, and
        says ``UNKNOWN_PURCHASE``.
    ``billing_page``
        the full address of the page the browser returns to, or a function asked once per call. A
        completed checkout returns with ``success=true&session_id=…`` — post that id to
        :meth:`verify_checkout` and the plan applies at once, without waiting for the webhook — and
        an abandoned one with ``canceled=true``.
    ``now``
        the clock, for tests: an aware UTC datetime.

    ``accept_unpaid_checkout``
        **UNSAFE.** ``checkout.session.completed`` is taken for a paid subscription whatever the
        session says: one still waiting for its money (a bank slip nobody has paid), and one that
        sold something else, both activate a plan. For a caller that checks the session itself.
    ``trust_event_status``
        ``False`` is **UNSAFE.** The subscription's status is then not read: every update is
        recorded as ``active``, a past-due or canceled one included, and a paid checkout counts
        without asking whether its subscription is live. Nor is the period of a webhook read from
        the subscription's item, where newer API versions put it. What :meth:`read_subscription` answers
        is always what Stripe says.
    """

    def __init__(self, *, api_key: Setting, webhook_secret: str, price_map: Mapping[str, str],
                 unknown_price_plan_id: str, billing_page: Setting,
                 now: Optional[Callable[[], datetime]] = None,
                 accept_unpaid_checkout: bool = False, trust_event_status: bool = True) -> None:
        self._api_key = api_key
        self._webhook_secret = webhook_secret
        self._price_map = dict(price_map)
        self._plan_by_price = {price: plan for plan, price in self._price_map.items() if price}
        self._unknown_price_plan_id = unknown_price_plan_id
        self._billing_page = billing_page
        self._now = now or (lambda: datetime.now(timezone.utc))
        # Only the literal boolean undoes a check: "false" read from a settings file does not.
        self._accept_unpaid_checkout = accept_unpaid_checkout is True
        self._trust_event_status = trust_event_status is not False

    def _sdk(self) -> Any:
        try:
            import stripe
        except ImportError as exc:
            raise RuntimeError(
                "Stripe SDK not installed — pip install 'cogno-meter[stripe]'") from exc
        key = self._api_key() if callable(self._api_key) else self._api_key
        if not key:
            raise RuntimeError("the Stripe secret key is not configured")
        # The SDK keeps its key in a module global. Setting it before each call, with no `await` in
        # between, is what lets two gateways with different keys share one event loop. What is read
        # from a thread carries its own (`_Questions`).
        stripe.api_key = key
        return stripe

    def _page(self) -> str:
        return self._billing_page() if callable(self._billing_page) else self._billing_page

    def _plan_for(self, price_id: Any) -> str:
        """The plan a price stands for. ``None`` = the price could not be read, and that was said."""
        if price_id in self._plan_by_price:
            return self._plan_by_price[price_id]
        if price_id is not None:
            logger.warning("event=stripe_price_unmapped — a paid price is not in price_map")
        return self._unknown_price_plan_id

    async def create_checkout(self, tenant_id: str, plan_id: str, *, customer_id: str = "") -> str:
        """Open a subscription checkout for ``plan_id`` and return its address."""
        price_id = self._price_map.get(plan_id, "")
        if not price_id:
            raise RuntimeError(f"no Stripe price is configured for plan {plan_id!r}")
        stripe = self._sdk()
        kwargs = {"customer": customer_id} if customer_id else {}
        page = self._page()            # read ONCE: success and cancel return to the same page
        session = _ask(
            "create_checkout", stripe.checkout.Session.create,
            client_reference_id=tenant_id,
            line_items=[{"price": price_id, "quantity": 1}], mode="subscription",
            # {CHECKOUT_SESSION_ID} is a Stripe template that the redirect expands.
            success_url=f"{page}?success=true&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{page}?canceled=true", **kwargs)
        return session.url

    async def verify_checkout(self, session_id: str) -> BillingEvent:
        """Confirm a checkout session directly with Stripe (the synchronous return path).

        The browser only supplies the session id; every fact (payment status, tenant, plan,
        period) comes from Stripe's answer. ``EVENT_IGNORED`` unless the session sold a
        subscription, nothing is owed on it, and the subscription is live now (``active`` or
        ``trialing``). The caller must still compare ``event.tenant_id`` with who is asking: a
        session id is not a credential."""
        stripe = self._sdk()
        asked, stripe_says = self._just_now(), _Questions(stripe.api_key)
        session = await stripe_says.ask("verify_checkout", stripe.checkout.Session.retrieve, session_id)
        payment = _field(session, "payment_status")
        refusal = _gives_no_plan(session, payment)
        if refusal:
            return self._ignored_checkout(refusal)
        sub = await stripe_says.ask("verify_checkout", stripe.Subscription.retrieve,
                                    _field(session, "subscription"))
        if self._must_be_live(payment) and _status_word(_field(sub, "status")) != "active":
            return self._ignored_checkout("subscription_not_live")
        price = self._price(sub)
        price_id = _field(price, "id")
        # Prefer what this session really charged (discounts included) over the recurring price.
        amount = (_amount(_field(session, "amount_total"), _field(session, "currency"))
                  or _amount(_field(price, "unit_amount"), _field(price, "currency")))
        return BillingEvent(
            type=EVENT_CHECKOUT_COMPLETED,
            tenant_id=_field(session, "client_reference_id") or "",
            customer_id=_field(session, "customer") or "",
            stripe_subscription_id=_field(session, "subscription"),
            plan_id=self._plan_for(price_id), status="active",
            expires_at=self._period_end(sub),
            cancel_at_period_end=bool(_field(sub, "cancel_at_period_end")),
            amount_charged=amount,
            occurred_at=asked,
            price_known=price_id in self._plan_by_price)

    async def read_subscription(self, subscription_id: str) -> BillingEvent:
        """What Stripe says about a subscription NOW, whatever a webhook said.

        ``read_at`` is when it was ASKED: a change made while Stripe answers is not in the answer. A price
        outside ``price_map`` names no plan (``price_known=False``). :class:`PaymentProviderError` when
        Stripe does not answer within :data:`ANSWER_WITHIN`, logged first."""
        stripe = self._sdk()
        asked = self._just_now()
        try:
            sub = await _Questions(stripe.api_key).ask(
                "read_subscription", stripe.Subscription.retrieve, subscription_id)
        except PaymentProviderError as exc:
            logger.warning("event=stripe_subscription_unread error=%s code=%s", exc.error, exc.code)
            raise
        price = self._price(sub)
        plan_id = self._plan_by_price.get(_field(price, "id"), "")
        return BillingEvent(
            type=EVENT_SUBSCRIPTION_UPDATED, customer_id=_field(sub, "customer") or "",
            stripe_subscription_id=subscription_id, plan_id=plan_id,
            status=_status_word(_field(sub, "status")), expires_at=self._period_end(sub),
            cancel_at_period_end=bool(_field(sub, "cancel_at_period_end")),
            amount_charged=_amount(_field(price, "unit_amount"), _field(price, "currency")),
            read_at=asked, price_known=bool(plan_id))

    def _must_be_live(self, payment: Any) -> bool:
        """Does this checkout count only while its subscription is live? One that took no money
        always does: the subscription is then the only thing that says it is worth a plan."""
        return self._trust_event_status or payment != "paid"

    @staticmethod
    def _price(sub: Any) -> Any:
        """What a subscription is charged at, or ``None`` when that cannot be read."""
        try:
            # Indexed, not `.items`: where the SDK's objects are dicts, that name is the method.
            return sub["items"]["data"][0]["price"]
        except Exception as exc:        # noqa: BLE001
            logger.warning("event=stripe_plan_unresolved error=%s", type(exc).__name__)
            return None

    @staticmethod
    def _period_end(sub: Any) -> str:
        """The end of the paid period. Newer API versions keep it on the subscription's item."""
        end = _field(sub, "current_period_end")
        if not end:
            end = _field(_field(_field(_field(sub, "items"), "data"), 0), "current_period_end")
        return _iso(end if isinstance(end, int) else None)

    @staticmethod
    def _ignored_checkout(reason: str) -> BillingEvent:
        logger.info("event=stripe_checkout_ignored reason=%s", reason)
        return BillingEvent(type=EVENT_IGNORED)

    async def create_portal(self, customer_id: str) -> str:
        """Open the customer's self-service portal and return its address."""
        stripe = self._sdk()
        session = _ask("create_portal", stripe.billing_portal.Session.create,
                       customer=customer_id, return_url=self._page())
        return session.url

    async def create_invoice_item(self, customer_id: str, *, amount: float, currency: str,
                                  description: str, idempotency_key: str = "") -> str:
        """Add a one-off charge to the customer's NEXT invoice. Returns the item id.

        This is how metered overage is collected: :func:`cogno_meter.billing.compute_bill` already
        knows the plan's allowance and rate, so an invoice item carries a finished number instead
        of duplicating the rate into a Stripe metered price — one place to change it, and no drift
        between the two.

        ``amount`` is in MAJOR units (12.5); see :func:`minor_units`. One that is not a finite number
        of zero or more, and a currency whose smallest unit is not one hundredth
        (:data:`MINOR_UNIT_DIGITS`), raise ``ValueError`` before anything is sent. ``description`` is
        printed on the customer's invoice.

        ``idempotency_key`` is what makes a retry safe: if the answer is lost after Stripe accepted
        the item, the same key returns the original instead of charging twice. The same key with
        different parameters raises :class:`IdempotencyError`.
        """
        if _digits(currency) != 2:
            raise ValueError(f"currency {currency.strip().upper()!r} has {_digits(currency)} decimals; "
                             "only two-decimal currencies can be converted and charged here")
        cents = minor_units(usable_number(amount, "amount"))
        stripe = self._sdk()
        opts = {"idempotency_key": idempotency_key} if idempotency_key else {}
        item = _ask("create_invoice_item", stripe.InvoiceItem.create,
                    customer=customer_id, amount=cents, currency=currency.lower(),
                    description=description, **opts)
        return str(getattr(item, "id", "") or "")

    async def verify_and_parse(self, payload: bytes, signature: str) -> BillingEvent:
        """Check a webhook's signature and normalize it.

        :class:`PaymentProviderError` for a bad signature; for a checkout with nothing to pay whose
        subscription could not be read; and for a settled one whose subscription is still
        ``incomplete``.
        Apply nothing and answer an error: Stripe sends the event again, for a few days. Every way
        out by an exception is logged first, because when Stripe gives up nothing else is left of the
        event."""
        try:
            return await self._read_webhook(payload, signature)
        except Exception as exc:            # noqa: BLE001 — logged by class, and raised as it came
            said = exc if isinstance(exc, PaymentProviderError) else PaymentProviderError(
                "read_webhook", type(exc).__name__)
            logger.warning("event=stripe_webhook_refused operation=%s error=%s code=%s",
                           said.operation, said.error, said.code)
            raise

    async def _read_webhook(self, payload: bytes, signature: str) -> BillingEvent:
        if not (self._webhook_secret or "").strip():       # anybody can sign with spaces
            raise RuntimeError("the Stripe webhook secret is not configured")
        stripe = self._sdk()
        _ask("verify_webhook", stripe.Webhook.construct_event,
             payload, signature, self._webhook_secret)
        return await self._normalize(json.loads(payload), stripe)

    async def _normalize(self, event: dict, stripe: Any) -> BillingEvent:
        etype = event.get("type")
        obj = event.get("data", {}).get("object", {})
        cust = obj.get("customer") or ""
        created = event.get("created")
        at = _iso(created if isinstance(created, int) else None)
        if etype == "checkout.session.completed":
            return await self._checkout_settled(obj, cust, at, stripe, obj.get("payment_status"))
        # A delayed method (a bank slip) completes the checkout first and settles it days later.
        if etype == "checkout.session.async_payment_succeeded":
            return await self._checkout_settled(obj, cust, at, stripe, "paid")
        if etype == "checkout.session.async_payment_failed":
            return self._ignored_checkout("payment_failed")
        if etype == "invoice.paid":
            # what the customer was actually charged for this invoice, proration included
            return BillingEvent(type=EVENT_INVOICE_PAID, customer_id=cust,
                                stripe_subscription_id=_invoice_subscription(obj),
                                expires_at=self._paid_through(obj),
                                amount_charged=_amount(obj.get("amount_paid"), obj.get("currency")),
                                occurred_at=at)
        if etype == "invoice.payment_failed":
            return BillingEvent(type=EVENT_PAYMENT_FAILED, customer_id=cust,
                                stripe_subscription_id=_invoice_subscription(obj), occurred_at=at)
        if etype == "customer.subscription.updated":
            plan_id = ""
            amount = 0.0
            items = obj.get("items", {}).get("data", [])
            if items:
                price = items[0].get("price", {})
                # An unknown price is left blank here, unlike a checkout's: there is a current plan
                # to keep.
                plan_id = self._plan_by_price.get(price.get("id"), "")
                # the recurring price after the update
                amount = _amount(price.get("unit_amount"), price.get("currency"))
            trusted = self._trust_event_status
            return BillingEvent(type=EVENT_SUBSCRIPTION_UPDATED, customer_id=cust,
                                stripe_subscription_id=obj.get("id") or "", plan_id=plan_id,
                                status=_status_word(obj.get("status")) if trusted else "active",
                                expires_at=(self._period_end(obj) if trusted
                                            else _iso(obj.get("current_period_end"))),
                                cancel_at_period_end=bool(obj.get("cancel_at_period_end")),
                                amount_charged=amount, occurred_at=at, price_known=bool(plan_id))
        if etype == "customer.subscription.deleted":
            return BillingEvent(type=EVENT_SUBSCRIPTION_DELETED, customer_id=cust,
                                stripe_subscription_id=obj.get("id") or "", occurred_at=at)
        return BillingEvent(type=EVENT_IGNORED)

    def _paid_through(self, invoice: Mapping[str, Any]) -> str:
        """The date an invoice pays up to: the latest period end among the subscription's OWN lines
        (:func:`_pays_for_time`), or ``""`` when that is not in the future. Prorations answer only on
        an invoice that has no such line: one left over from before a change can end later than the
        period the customer is now in.

        A renewal that also collects one-off items lists THEM first."""
        now = self._now().timestamp()
        ends = []
        for line in (invoice.get("lines") or {}).get("data") or []:
            end, whole = ((line or {}).get("period") or {}).get("end"), _pays_for_time(line or {})
            if whole is not None and isinstance(end, int) and end > now:
                ends.append((whole, end))
        return _iso(max(ends)[1] if ends else None)

    async def _checkout_settled(self, session: Mapping[str, Any], customer: str, at: str, stripe: Any,
                                payment: Any) -> BillingEvent:
        """A checkout Stripe calls finished. ``payment`` says whether anything is owed on it.

        Only a checkout says whose a subscription is, so a settled one is not dropped while that
        subscription can still be paid for: later events would find nobody. One that is ``incomplete``
        is about to change, because the payment and the subscription are updated one after the other:
        it is raised, and Stripe sends the event again. One that has stopped being paid since is
        recorded as what it is now, ``past_due``."""
        sub_id = session.get("subscription") or ""
        settled = payment in _SETTLED
        if self._accept_unpaid_checkout:
            payment = "paid"
        else:
            refusal = _gives_no_plan(session, payment)
            if refusal:
                return self._ignored_checkout(refusal)
        asked = self._just_now()
        sub = await self._read_back(sub_id, stripe, payment)
        status, expires_at = "active", ""
        if sub is not None and self._must_be_live(payment):
            now = _field(sub, "status")
            if settled and now == "incomplete":
                raise PaymentProviderError("read_subscription", "SubscriptionNotLive", now)
            status, expires_at = _status_word(now), self._period_end(sub)
            if status == "canceled" or (status != "active" and not settled):
                return self._ignored_checkout("subscription_not_live")
        price_id = _field(self._price(sub), "id") if sub is not None else None
        return BillingEvent(
            type=EVENT_CHECKOUT_COMPLETED, tenant_id=session.get("client_reference_id") or "",
            customer_id=customer, stripe_subscription_id=sub_id,
            plan_id=self._plan_for(price_id), status=status, expires_at=expires_at,
            cancel_at_period_end=bool(_field(sub, "cancel_at_period_end")),
            # the session's charged total, net of any discount
            amount_charged=_amount(session.get("amount_total"), session.get("currency")),
            occurred_at=at, read_at=asked if sub is not None else "",
            price_known=price_id in self._plan_by_price)

    def _just_now(self) -> str:
        """For what is read live: taken BEFORE asking, in whole seconds like the provider's events."""
        return self._now().replace(microsecond=0).isoformat()

    @staticmethod
    async def _read_back(sub_id: str, stripe: Any, payment: Any) -> Any:
        """The subscription a checkout created, because the webhook carries neither its plan, its
        period nor its status.

        ``None`` when a PAID one could not be read: the payment is real whether or not this second
        call works. With nothing paid there is only the subscription to go by, so the failure is
        raised and Stripe sends the event again."""
        if not sub_id:
            return None
        try:
            return await _Questions(stripe.api_key).ask(
                "read_subscription", stripe.Subscription.retrieve, sub_id)
        except PaymentProviderError as exc:
            if payment != "paid":
                raise
            logger.warning("event=stripe_plan_unresolved error=%s", exc.error)
            return None
