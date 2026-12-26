"""
cogno_meter.subscriptions — which plan a customer is on, and whether it is live right now.

A :class:`~cogno_meter.types.Plan` is a catalog entry (allowance, rates). A :class:`Subscription`
is one customer's instance of a plan: its status, its period, the payment provider's ids. The
catalog is the caller's, and so is the durable store — this module holds the row's shape, the
:class:`SubscriptionStore` port with an in-memory adapter, and the ONE definition of the question
every gate asks: *is this subscription live, and which plan does that mean?*

No plan id is built in. Where a customer without a live subscription must be put on some plan, the
caller names it (``default_plan_id``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol, TypeGuard, runtime_checkable


@dataclass(frozen=True)
class Subscription:
    """A customer's live plan instance. ``plan_id`` keys the caller's catalog; the rest is the
    per-customer state the billing view and the plan gates read."""

    tenant_id: str
    plan_id: str
    name: str = ""                    # the plan's display name, as the catalog said it
    status: str = "inactive"          # active | inactive | canceled | past_due
    # What this customer was sold, per period. ``0`` is a term like any other: no monthly quota. ``None``
    # is an allowance nobody stated, and a subscription that states nothing is not an unlimited one:
    # whoever reads the row takes the plan's, or refuses.
    monthly_token_limit: Optional[int] = None
    overage_price: float = 0.0
    price_brl: float = 0.0            # what was really charged for the period (plan currency)
    expires_at: str = ""              # ISO timestamp or "" (no expiry)
    cancel_at_period_end: bool = False
    stripe_customer_id: str = ""
    stripe_subscription_id: str = ""
    # Administrative grant marks: a REAL subscription given without charge. A non-empty
    # ``granted_by`` is what makes a grant distinguishable from a paid subscription a year later.
    # Both survive a plan change, by two DIFFERENT mechanisms, and only one of them is automatic:
    #   * the end of a subscription builds the new row from the current one, so it carries the marks for
    #     free;
    #   * a plan update builds a FRESH row, so ``billing_events.apply_billing_event`` carries them
    #     forward explicitly.
    # A completed checkout also builds a fresh row and deliberately does NOT carry them: a real
    # payment is a paid conversion, and the grant ends there.
    granted_by: str = ""              # who granted it; "" = not a grant
    granted_at: str = ""              # ISO timestamp of the grant; "" = not a grant
    # As of when the facts on this row were true: when they happened, or when the provider was asked —
    # not when they were written. Webhooks arrive late, twice and out of order, and only these tell old
    # facts from news: ``billing_events.apply_billing_event`` writes them and compares with them what it
    # was told or read. A durable store must keep all three. Three and not one, because facts can be old
    # about the state and still be the only ones that name the plan.
    bought_at: str = ""               # the newest checkout whose plan could be named
    terms_at: str = ""                # the newest facts that said which plan this is
    state_at: str = ""                # the newest facts of any kind; "" = not known


@runtime_checkable
class SubscriptionStore(Protocol):
    """Per-customer subscription state — one row per ``tenant_id``. Async: real adapters do I/O."""

    async def get(self, tenant_id: str) -> Optional[Subscription]: ...
    async def put(self, sub: Subscription) -> None: ...
    # reverse lookup, for the provider's events that carry only its own customer id
    async def get_by_customer(self, customer_id: str) -> Optional[Subscription]: ...


class InMemorySubscriptionStore:
    """Process-local subscriptions, for development and tests. A deployment injects a durable one."""

    def __init__(self, seed: Optional[dict[str, Subscription]] = None) -> None:
        self._by_tenant: dict[str, Subscription] = dict(seed or {})

    async def get(self, tenant_id: str) -> Optional[Subscription]:
        return self._by_tenant.get(tenant_id)

    async def put(self, sub: Subscription) -> None:
        self._by_tenant[sub.tenant_id] = sub

    async def get_by_customer(self, customer_id: str) -> Optional[Subscription]:
        if not customer_id:
            return None
        return next((s for s in self._by_tenant.values()
                     if s.stripe_customer_id == customer_id), None)


# ── "is this subscription live RIGHT NOW?" — ONE definition ────────────────────────────────
#
# The ``status`` column alone does not answer it. Only a provider event ever changes that column,
# so a subscription whose period simply ran out keeps ``status="active"`` forever. A gate that
# compares the date and a panel that reads the column then disagree about the same row: every
# request is refused while the screen says "active", and the customer has nothing to act on.
# Validity is therefore always the status AND the date, and it is asked here.


def parse_instant(value: Any) -> Optional[datetime]:
    """An ISO timestamp as an aware datetime, or ``None`` when it is blank or not a date. A date
    with no offset is read as UTC."""
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=timezone.utc)


def subscription_expired(sub: Any, *, now: Optional[Callable[[], datetime]] = None) -> bool:
    """Has the paid period ended? A blank ``expires_at`` means "no end date", not "expired".

    An unparseable date reads as NOT expired on purpose: a malformed column must not lock a paying
    customer out. A date with no offset is read as UTC. ``now`` injects the clock.
    """
    exp = parse_instant(getattr(sub, "expires_at", "")) if sub is not None else None
    if exp is None:
        return False
    return (now() if now is not None else datetime.now(timezone.utc)) > exp


def subscription_active(
        sub: Any, *, now: Optional[Callable[[], datetime]] = None) -> TypeGuard[Subscription]:
    """Is the customer on their plan right now? ``status`` says ``active`` AND the period has not
    ended.

    Narrows: an active subscription is by definition PRESENT, so the caller does not re-check
    ``sub is not None`` beside the call.
    """
    return (bool(sub) and getattr(sub, "status", "") == "active"
            and not subscription_expired(sub, now=now))


def live_plan_id(sub: Any, *, default_plan_id: str,
                 now: Optional[Callable[[], datetime]] = None) -> str:
    """The plan the customer is on RIGHT NOW: the subscription's ``plan_id`` when it is active
    (:func:`subscription_active`), else ``default_plan_id``.

    An absent, inactive, past-due, canceled or expired subscription runs on the default. Resolve
    the plan through this rather than reading ``sub.plan_id``: a row keeps the id of the plan it
    was on long after it stopped being paid for.
    """
    return str(sub.plan_id) if subscription_active(sub, now=now) else default_plan_id


def effective_status(sub: Any, *, now: Optional[Callable[[], datetime]] = None) -> str:
    """The status a person should be SHOWN — the stored one, unless the period silently ended.

    Only ever rewrites ``active`` (to ``expired``): a subscription already marked ``past_due``,
    ``canceled`` or anything else keeps its own word, because that word carries information this
    function does not have.
    """
    stored = str(getattr(sub, "status", "") or "") if sub is not None else ""
    if stored == "active" and subscription_expired(sub, now=now):
        return "expired"
    return stored
