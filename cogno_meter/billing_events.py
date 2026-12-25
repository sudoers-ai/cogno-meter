"""
cogno_meter.billing_events — what a payment provider's event does to a subscription.

Three pieces, so the state logic is testable without any provider:

* :class:`BillingEvent` — a webhook normalized to what the subscription needs;
* :class:`BillingGateway` — the port a provider adapter implements
  (:mod:`cogno_meter.stripe_gateway` is one): it **verifies and parses** a webhook, and **reads
  back** what a subscription is now;
* :func:`apply_billing_event` — applies the event to a
  :class:`~cogno_meter.subscriptions.SubscriptionStore`.

Plan limits come from the caller's catalog (``{plan_id: Plan}``). No plan id is built in.

The defaults are the safe reading of an event: about the stored subscription, for what the provider
says NOW and not for what the event said, never a limit nobody chose. The two keywords that undo that
are marked UNSAFE.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from cogno_meter.subscriptions import Subscription, SubscriptionStore, parse_instant
from cogno_meter.types import Plan

logger = logging.getLogger("cogno_meter.billing_events")

# The event kinds a subscription reacts to (everything else → "ignored").
EVENT_CHECKOUT_COMPLETED = "checkout_completed"
EVENT_INVOICE_PAID = "invoice_paid"
EVENT_PAYMENT_FAILED = "payment_failed"
EVENT_SUBSCRIPTION_UPDATED = "subscription_updated"
EVENT_SUBSCRIPTION_DELETED = "subscription_deleted"
EVENT_IGNORED = "ignored"


@dataclass(frozen=True)
class BillingEvent:
    """A provider's webhook, normalized.

    An adapter fills ``stripe_subscription_id`` and ``occurred_at`` on EVERY event it can: they are
    what tells a late event, or one about another subscription, from news.
    """

    type: str
    tenant_id: str = ""              # named by a checkout; else resolved through the customer id
    customer_id: str = ""
    stripe_subscription_id: str = ""
    plan_id: str = ""
    status: str = ""                 # active | past_due | canceled
    expires_at: str = ""             # ISO timestamp or ""
    cancel_at_period_end: bool = False
    # What the provider ACTUALLY charged, in major units (12.5, not 1250) — the source of truth for
    # what the customer paid. 0.0 = the event carried no amount, and applying it falls back to the
    # catalog's price.
    amount_charged: float = 0.0
    # When it happened, by the provider's clock (ISO), not when it was delivered. "" = not known.
    occurred_at: str = ""
    # When the adapter ASKED for the facts above, if it read them back instead of being sent them: a
    # checkout names a subscription, and the plan is the one it has now. "" = as of ``occurred_at``, so
    # an update is not believed: it is read back first.
    read_at: str = ""
    # False = the adapter cannot name the price, or could not read it back; ``plan_id`` is then a
    # stand-in, or blank, for a customer who has no plan. Where there is one, nothing replaces it.
    price_known: bool = True


@runtime_checkable
class BillingGateway(Protocol):
    """The provider seam. Async: an adapter does network I/O."""

    async def create_checkout(self, tenant_id: str, plan_id: str, *,
                              customer_id: str = "") -> str: ...   # → checkout url
    async def create_portal(self, customer_id: str) -> str: ...    # → portal url
    async def verify_and_parse(self, payload: bytes, signature: str) -> BillingEvent: ...
    # The synchronous return path: confirm a checkout session directly with the provider.
    # EVENT_IGNORED unless nothing is owed on it and its subscription is live now.
    async def verify_checkout(self, session_id: str) -> BillingEvent: ...
    # What the provider says about a subscription NOW, asked in this call and never remembered: a
    # ``subscription_updated`` with this id, the status, the plan, the end of the period, and in
    # ``read_at`` the time it ASKED. Raises when the provider does not answer.
    async def read_subscription(self, subscription_id: str) -> BillingEvent: ...


class BillingOutcome(str, Enum):
    """What :func:`apply_billing_event` did with an event.

    True in a condition — and ``ok`` — for :attr:`APPLIED` alone. Every other member is falsy,
    :attr:`UNKNOWN_PLAN` included: there the row was written and somebody still has to act, so it
    must not pass for a success. Ask ``written`` to know whether the row changed.

    Decide on the member, and on nothing else: ``NOT_READ_BACK``, ``UNKNOWN_PURCHASE``,
    ``UNKNOWN_PLAN`` and ``UNKNOWN_CUSTOMER`` are the ones to answer the provider with an error for,
    because the same event can be applied when it comes again.
    """

    #: The event is on the row. A checkout may have put ANOTHER subscription there: compare the ids.
    APPLIED = "applied"
    #: Everything the event said is on the row EXCEPT the plan, because nobody knows which one was
    #: paid for: the catalog does not have it, or the gateway could not name its price. A person has
    #: to look.
    UNKNOWN_PLAN = "unknown_plan"
    #: A checkout sold something nobody can name to a customer who HAS a plan. Nothing was written: the
    #: plan on the row is not what this payment bought, so the purchase takes neither its place nor its
    #: name, and what happens to the real subscription is still followed. A person has to look.
    UNKNOWN_PURCHASE = "unknown_purchase"
    #: The provider could not be asked what the subscription is now, or gave no usable answer; or no
    #: ``gateway`` was given. Nothing was written: on the event's word alone, a customer who paid can be
    #: cut, and one who owes can be served.
    NOT_READ_BACK = "not_read_back"
    #: Not an event a subscription reacts to.
    IGNORED = "ignored"
    #: Nobody on record matches it. An invoice can arrive before the checkout that creates the row.
    UNKNOWN_CUSTOMER = "unknown_customer"
    #: It is about another subscription than the one on the row, or does not say which. Every
    #: subscription is another one for a courtesy, or a plan that never started, with none of its own.
    #: When it is an ``invoice_paid`` that names one, somebody pays for a subscription no row follows.
    OTHER_SUBSCRIPTION = "other_subscription"
    #: Something that happened after it is already on the row.
    OLDER_EVENT = "older_event"
    #: The subscription on the row is canceled, and a canceled subscription does not come back.
    SUBSCRIPTION_ENDED = "subscription_ended"

    @property
    def ok(self) -> bool:
        """The event was applied whole, and nobody has to do anything."""
        return self is BillingOutcome.APPLIED

    @property
    def written(self) -> bool:
        """The row changed, in full (``APPLIED``) or without its plan (``UNKNOWN_PLAN``)."""
        return self in (BillingOutcome.APPLIED, BillingOutcome.UNKNOWN_PLAN)

    def __bool__(self) -> bool:
        return self.ok


_KINDS = frozenset({EVENT_CHECKOUT_COMPLETED, EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED,
                    EVENT_SUBSCRIPTION_UPDATED, EVENT_SUBSCRIPTION_DELETED})
#: The two kinds that describe the whole subscription, plan included. The others say one thing.
_SNAPSHOTS = frozenset({EVENT_CHECKOUT_COMPLETED, EVENT_SUBSCRIPTION_UPDATED})
#: What ``read_subscription`` may answer as a status.
_STATUSES = frozenset({"active", "past_due", "canceled"})


def _older(event_at: str, row_at: str) -> bool:
    """Did the event happen before what the row already knows? Not when either time is missing, nor
    on a tie: a provider's clock has whole seconds, and one action emits several events in one."""
    event_time, row_time = parse_instant(event_at), parse_instant(row_at)
    return event_time is not None and row_time is not None and event_time < row_time


def _is_purchase(event: BillingEvent, current: Subscription) -> bool:
    """A checkout of a subscription that is not the one on the row — the one event that replaces it."""
    return (event.type == EVENT_CHECKOUT_COMPLETED
            and event.stripe_subscription_id not in ("", current.stripe_subscription_id))


def _would_take_a_plans_place(event: BillingEvent, current: Subscription, default_plan_id: str) -> bool:
    """Is this a new purchase, on a row that holds a plan it did not pay for?

    Whatever the plan's status and date: one that is owed, expired or not started is not what this
    payment bought either. A courtesy is a plan under any name; a canceled row holds none. A checkout
    that names no subscription may be a new one, so it is taken for one."""
    stored = current.stripe_subscription_id
    return (event.type == EVENT_CHECKOUT_COMPLETED
            and not (stored and event.stripe_subscription_id == stored)
            and current.status != "canceled"
            and (current.plan_id != default_plan_id or bool(current.granted_by)))


def _refusal(event: BillingEvent, current: Subscription) -> Optional[BillingOutcome]:
    """Why this event must not touch this row, or ``None``."""
    if _is_purchase(event, current):
        # The same second is not later: one action does not sell two subscriptions.
        bought = parse_instant(event.occurred_at)
        same = bought is not None and bought == parse_instant(current.bought_at)
        return (BillingOutcome.OLDER_EVENT if same or _older(event.occurred_at, current.bought_at)
                else None)
    stored = current.stripe_subscription_id
    if event.type != EVENT_CHECKOUT_COMPLETED and (
            event.stripe_subscription_id != stored if stored else
            current.granted_by or current.status == "inactive"):
        # With no subscription on it, a courtesy or a plan that never started was not sold by the
        # provider, and is not what its events are about.
        return BillingOutcome.OTHER_SUBSCRIPTION
    if event.type == EVENT_SUBSCRIPTION_DELETED and stored:
        return None                     # an end is final: nothing that happened later undoes it
    if current.status == "canceled" and (event.type != EVENT_CHECKOUT_COMPLETED
                                         or event.stripe_subscription_id):
        return BillingOutcome.SUBSCRIPTION_ENDED
    if _is_hearsay(event):
        return None                     # it is not what the row gets, so its age decides nothing
    when = event.read_at or event.occurred_at
    if _older(when, current.state_at) and (
            event.type not in _SNAPSHOTS or _older(when, current.terms_at)):
        return BillingOutcome.OLDER_EVENT
    return None


def _is_hearsay(event: BillingEvent) -> bool:
    """Does the event say what a subscription WAS, or only a part of what it is?

    An invoice says that it was paid, or not, and nothing of what else is owed or was bought since. An
    update was true when it was sent. Neither can be put in order by its time alone: the subscription
    has to be read back. An update with a ``read_at`` was."""
    return event.type in (EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED) or (
        event.type == EVENT_SUBSCRIPTION_UPDATED and parse_instant(event.read_at) is None)


async def _read_back(event: BillingEvent, gateway: Optional[BillingGateway],
                     state_at: str) -> Optional[BillingEvent]:
    """What the provider says NOW about the event's subscription, or ``None``, with a WARNING, when
    nobody can say. An answer older than the row (``state_at``) is somebody's memory of one."""
    if gateway is None:
        reason = "no_gateway"
    else:
        try:
            now = await gateway.read_subscription(event.stripe_subscription_id)
        except Exception as exc:        # noqa: BLE001 — by its class: the text is somebody else's
            reason = type(exc).__name__
        else:
            if (not isinstance(now, BillingEvent) or now.type != EVENT_SUBSCRIPTION_UPDATED
                    or _is_hearsay(now) or now.status not in _STATUSES
                    or now.stripe_subscription_id != event.stripe_subscription_id):
                reason = "unusable_answer"
            elif _older(now.read_at, state_at):
                reason = "older_answer"
            else:
                # An invoice's amount is the price of the period it pays for, and only of that one.
                paid = (event.amount_charged if event.type == EVENT_INVOICE_PAID
                        and event.expires_at and event.expires_at == now.expires_at else 0.0)
                return replace(now, customer_id=event.customer_id or now.customer_id,
                               amount_charged=paid or now.amount_charged)
    logger.warning("event=billing_event_not_read_back kind=%s reason=%s", event.type, reason)
    return None


def _plan_fields(plan_id: str, plans: Mapping[str, Plan]) -> dict[str, Any]:
    plan = plans.get(plan_id)
    return {"plan_id": plan_id,
            "name": getattr(plan, "name", plan_id.title()),
            "monthly_token_limit": getattr(plan, "monthly_token_limit", 0),
            "overage_price": getattr(plan, "overage_price", 0.0),
            "price_brl": getattr(plan, "base_price", 0.0)}


def _terms_of_unknown_plan(event: BillingEvent, current: Optional[Subscription],
                           default_plan_id: str, plans: Mapping[str, Plan]) -> dict[str, Any]:
    """The terms when nobody knows which plan the event is about: the ones the customer has. The
    event's stand-in, or else the default plan, is only for a customer with no plan of their own."""
    stand_in = event.plan_id if event.plan_id in plans else default_plan_id
    if current is not None and current.status != "canceled" and (
            current.plan_id != default_plan_id or stand_in == default_plan_id):
        return {"plan_id": current.plan_id, "name": current.name,
                "monthly_token_limit": current.monthly_token_limit,
                "overage_price": current.overage_price, "price_brl": current.price_brl}
    if stand_in not in plans:
        raise ValueError(f"the catalog has no plan {default_plan_id!r} (default_plan_id), and there "
                         "are no other limits for a customer whose plan is unknown")
    return _plan_fields(stand_in, plans)


async def apply_billing_event(event: BillingEvent, *, subscriptions: SubscriptionStore,
                              plans: Mapping[str, Plan], default_plan_id: str,
                              gateway: Optional[BillingGateway] = None,
                              accept_out_of_order: bool = False,
                              zero_limits_for_unknown_plan: bool = False) -> BillingOutcome:
    """Apply a normalized event to the customer's subscription.

    The customer is ``event.tenant_id`` or, for an event that names only the provider's customer,
    whoever ``subscriptions.get_by_customer`` finds.

    =====================  =====================================================================
    event                  effect
    =====================  =====================================================================
    checkout completed     a fresh row: the event's status (``active`` when it carries none), the
                           catalog's limits for ``event.plan_id``, the amount really charged
    invoice paid,          the subscription is READ BACK through ``gateway``, and the row gets what
    payment failed,        the provider says now: status, plan, period, pending cancellation. What the
    subscription updated   event itself said is not used, except the amount of an invoice for the
                           period the subscription is in
    subscription deleted   ``canceled``, on ``default_plan_id``
    =====================  =====================================================================

    **Webhooks arrive late, twice and out of order**, and an event does not say what happened after it:
    an old invoice paid today says nothing of the year bought yesterday. So:

    * only a checkout puts another subscription on the row. Any other event about a subscription
      that is not the stored one, or that does not say which it is about, changes nothing; nor does
      any when the row is a courtesy, or a plan that never started, with no subscription;
    * a canceled subscription does not come back: only the checkout of a new one reactivates;
    * any other event is only the news that something changed, whatever its age. The answer of
      :meth:`BillingGateway.read_subscription` is what is written. When it raises, when it is not
      usable (see the port), when it is older than the row, or with no ``gateway``, nothing is
      written: the outcome is ``NOT_READ_BACK``, with a WARNING, and the event has to come again;
    * a checkout, or an update that the adapter read back itself (``read_at``), is compared with the
      row, ``state_at``: an older one does not change that state. An old update still brings its plan
      when nothing newer named one.

    An event or a row with no time cannot be compared and is applied; the other rules hold.

    **A plan nobody can name changes no terms** — one the catalog does not know, or an event with
    ``price_known=False``:

    * a PURCHASE — a checkout of anything but the subscription on the row — is not written at all when
      the customer has a plan: it did not pay for that plan, and must not put its own id and date under
      it. The outcome is ``UNKNOWN_PURCHASE``;
    * an event about the subscription on the row leaves the plan and the limits as they are. The rest
      of it is applied, and the outcome is ``UNKNOWN_PLAN``;
    * a customer who has only the default plan, or a canceled one, gets the event's stand-in when the
      catalog has it, else ``default_plan_id``: also ``UNKNOWN_PLAN``.

    ``plans`` is the caller's catalog, and it is required: limits come from nowhere else, and one of
    ``0`` means "no limit" to :func:`~cogno_meter.budget.evaluate_budget`. So this raises
    ``ValueError`` rather than write a limit nobody chose, when the plan is unknown, there are no
    terms to keep and the catalog lacks the default plan too.

    ``default_plan_id`` is the plan of a customer who has none (the free tier, usually). It is
    required: only the caller's catalog knows its name.

    One event at a time for each customer: this reads the row, asks the provider and then writes, so two
    that run together can undo each other.

    Only the literal ``True`` arms either of these:

    ``accept_out_of_order``
        **UNSAFE.** Every event is applied as it arrives and nothing is read back, whatever
        subscription it is about and however old it is: an invoice gives its own period, a failed
        payment is ``past_due``, and an update that carries no status is recorded as active. A delayed
        invoice then reactivates a canceled customer, and the end of an old subscription cancels
        the one being paid for. For a caller that already orders and filters its events.
    ``zero_limits_for_unknown_plan``
        **UNSAFE.** A plan the catalog does not know is recorded as it came, with limits of ``0``.
        ``evaluate_budget`` reads that as "no limit", so an unmapped price gives unlimited usage.
        For a caller that never reads limits from the row.
    """
    if event.type not in _KINDS:
        return BillingOutcome.IGNORED

    tenant_id = event.tenant_id
    current: Optional[Subscription] = None
    if tenant_id:
        current = await subscriptions.get(tenant_id)
    elif event.customer_id:
        current = await subscriptions.get_by_customer(event.customer_id)
        tenant_id = current.tenant_id if current else ""
    if not tenant_id or (current is None and event.type not in _SNAPSHOTS):
        return BillingOutcome.UNKNOWN_CUSTOMER

    in_order = accept_out_of_order is not True
    kept = current                  # what a silent event leaves as it was
    if in_order and current is not None:
        refusal = _refusal(event, current)
        if refusal is not None:
            return refusal
        if _is_purchase(event, current):
            kept = None             # the previous subscription's period is not the new one's
    if in_order and _is_hearsay(event):
        if not event.stripe_subscription_id:
            return BillingOutcome.OTHER_SUBSCRIPTION        # an invoice for a one-off sale, usually
        now = await _read_back(event, gateway, current.state_at if current is not None else "")
        if now is None:
            return BillingOutcome.NOT_READ_BACK
        event = now
    when = (event.read_at or event.occurred_at) if in_order else ""
    known_since = kept if in_order else None
    # the row, when it already holds news from after this event
    newer = known_since if known_since and _older(when, known_since.state_at) else None

    if event.type in _SNAPSHOTS:
        known = event.price_known and event.plan_id in plans
        if known or zero_limits_for_unknown_plan is True:
            f = _plan_fields(event.plan_id, plans)
            f["plan_id"] = event.plan_id or (current.plan_id if current else default_plan_id)
        elif current is not None and _would_take_a_plans_place(event, current, default_plan_id):
            return BillingOutcome.UNKNOWN_PURCHASE
        else:
            f = _terms_of_unknown_plan(event, current, default_plan_id, plans)
        outcome = BillingOutcome.APPLIED if known else BillingOutcome.UNKNOWN_PLAN

        if newer is not None:
            # News about the plan, old about everything else: what was charged since, the period and
            # the status stay as the newer event left them.
            del f["price_brl"]
            await subscriptions.put(replace(newer, terms_at=when if known else newer.terms_at, **f))
            return outcome

        # Record what was ACTUALLY charged, not the catalog's list price: the two are independent
        # sources of truth, so a discount, a proration or a price changed on one side makes "paid"
        # and "recorded" differ. The catalog answers only when the event carried no amount.
        if event.amount_charged > 0:
            f["price_brl"] = event.amount_charged
        is_update = event.type == EVENT_SUBSCRIPTION_UPDATED
        # An UPDATE of an existing subscription carries the administrative-grant marks forward (an
        # update must not erase who granted it); a CHECKOUT is a real payment, and clears them.
        # Resolved into a pair here rather than at the two call sites below, which is how the two
        # marks would drift apart.
        granted_by, granted_at = ((current.granted_by, current.granted_at)
                                  if is_update and current is not None else ("", ""))
        kept_status = known_since.status if is_update and known_since is not None else "active"
        # `bought_at` and `terms_at` are about plans that were NAMED. A purchase nobody could name does
        # not make an earlier one, delivered after it, old news; and it is named when it is told again.
        # An update, or a named checkout told again, does not move the purchase.
        bought_at = current.bought_at if in_order and current is not None else ""
        if known and not is_update:
            bought_at = (known_since.bought_at if known_since and known_since.terms_at else "") or (
                event.occurred_at if in_order else "")
        await subscriptions.put(Subscription(
            tenant_id=tenant_id, **f, status=event.status or kept_status,
            expires_at=event.expires_at or (kept.expires_at if kept else ""),
            cancel_at_period_end=event.cancel_at_period_end,
            stripe_customer_id=event.customer_id or (current.stripe_customer_id if current else ""),
            stripe_subscription_id=event.stripe_subscription_id or (
                current.stripe_subscription_id if current else ""),
            granted_by=granted_by, granted_at=granted_at,
            bought_at=bought_at,
            terms_at=(when if known else "") or (known_since.terms_at if known_since else ""),
            state_at=when or (known_since.state_at if known_since else "")))
        return outcome

    assert current is not None          # the other kinds never create a row (checked above)
    if event.type == EVENT_INVOICE_PAID:
        # A renewal or proration invoice carries the real amount of this period — keep the recorded
        # price in step with it, else it drifts back to the first checkout's.
        changed = replace(
            current, status="active", expires_at=event.expires_at or current.expires_at,
            cancel_at_period_end=False,
            price_brl=event.amount_charged if event.amount_charged > 0 else current.price_brl)
    elif event.type == EVENT_PAYMENT_FAILED:
        changed = replace(current, status="past_due")
    else:
        changed = replace(current, status="canceled", plan_id=default_plan_id,
                          cancel_at_period_end=False)
    if when and newer is None:
        changed = replace(changed, state_at=when)
    await subscriptions.put(changed)
    return BillingOutcome.APPLIED
