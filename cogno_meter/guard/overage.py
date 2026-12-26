"""Overage billing: the excess of a CLOSED period becomes one invoice item, at most once.

:func:`cogno_meter.evaluate_budget` stops a plan with no overage price at its allowance and lets the
others run past it. This module charges what those used beyond it.

**One period is charged at most once**, by two marks taken in this order:

1. the CLAIM, one conditional write on ``(tenant, period)`` in the deployment's store. Only the
   caller that gets ``True`` goes on, whatever the number of workers;
2. the provider's idempotency key, ``overage:<tenant>:<period>``.

A claim is given back only when the charge certainly did not happen: the gateway raised
:class:`ChargeRejected`. Any other failure leaves the outcome UNKNOWN (the provider may have taken
the item and the answer was lost), so the claim stays, :class:`OverageUnsettled` is raised, and a
person or a lookup at the provider settles it. So does a claim found held by an earlier run when
``charge_of`` knows no charge for it: that run died half way. A provider remembers an idempotency key for a limited
time, so sending the same key again on a later run is not a safe retry. The cost of this order is
money not collected until somebody looks, never money collected twice.

**A period is charged by the terms of that period** (:class:`PeriodTerms`), which the deployment wrote
down while it was open. The subscription row and the catalogue hold today's: a tenant that moved to a
smaller plan would pay for usage its old allowance covered. Where the terms of the period cannot be
had, :class:`PeriodTermsUnavailable` is raised and the period stays chargeable.

Nothing is charged unless ``charge=True``. Without it a run computes and reports the same amounts,
claims nothing and never touches the gateway.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Protocol

from cogno_meter.guard._numbers import (UnreadableValue, named_set, read_amount, read_count,
                                        read_whole)
from cogno_meter.guard.plans import PlanDefinition
from cogno_meter.types import Bill, Plan

logger = logging.getLogger(__name__)

_CENTS = Decimal("0.01")
_PER_MILLION = Decimal(1_000_000)
_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")

#: The audit actions of a charge and of a rehearsed one.
BILLED_ACTION = "OVERAGE_BILLED"
DRY_RUN_ACTION = "OVERAGE_DRY_RUN"


class OriginLedgerUnavailable(RuntimeError):
    """The ledger that splits usage by the key it ran on could not answer. Not the same as "no
    usage on the tenant's own key": the full price must not be charged off a missing read."""


class PeriodTermsUnavailable(RuntimeError):
    """Nobody could say which allowance and price a period ran under. Today's are never used in their
    place: they charge a tenant that changed plan for a contract it did not have."""


class ChargeRejected(Exception):
    """Raised by a gateway when the provider ANSWERED that it created nothing. It gives the period
    back for a later run, so a timeout or a lost connection must never be reported as one."""


class OverageUnsettled(RuntimeError):
    """The period is claimed and no charge is known for it: the outcome of one was lost, the claim
    could not be given back, or the run that took it died. The claim stays, and no run retries it."""

    _says = "is claimed and no charge is known for it"

    def __init__(self, tenant_id: str, period: str) -> None:
        self.tenant_id = tenant_id
        self.period = period
        super().__init__(f"the overage of period {period} {self._says}")


class ContractGone(OverageUnsettled):
    """By its terms the period owes money, no charge is known for it, and there is no subscription left to
    say who pays. Nothing is claimed for it here, and every run says it again."""

    _says = "is owed and its subscription is gone"


class PeriodNotClosed(ValueError):
    """The period is still accruing: charging it would mark it billed and lose the rest of it."""


# ── the arithmetic ────────────────────────────────────────────────────────────────────────────


def overage_split_tokens(*, overage_tokens: int, tenant_tokens: int,
                         total_tokens: int) -> "tuple[int, int]":
    """``(own_key_part, full_part)`` of the overage: the ONE definition of the proportion.

    ``tenant_tokens / total_tokens`` is the share of the period that ran on the tenant's own key.
    Integers only, so no token is lost to a float. The share is clamped to ``0..1``; no overage, or
    no total to divide by, gives nothing to the own key."""
    overage = max(0, read_whole(overage_tokens, "overage_tokens"))
    total = read_whole(total_tokens, "total_tokens")
    own = read_whole(tenant_tokens, "tenant_tokens")
    if overage == 0 or total <= 0:
        return 0, overage
    own_part = (overage * min(max(own, 0), total)) // total
    return own_part, overage - own_part


def discounted_overage_brl(*, overage_tokens: int, tenant_tokens: int, total_tokens: int,
                           rate: float, own_key_factor: float) -> float:
    """The price of an overage, in the plan currency: the ONLY place the rounding lives.

    ``rate`` is per 1M tokens; the part run on the tenant's own key costs ``rate × own_key_factor``.
    Carried in decimal and rounded half-up to the cent ONCE, over the whole amount, so an estimate
    and a charge computed from the same numbers agree to the cent."""
    price = read_amount(rate, "overage rate")
    factor = read_amount(own_key_factor, "own_key_factor")
    if price is None or factor is None or factor > 1:
        raise UnreadableValue("overage rate" if price is None else "own_key_factor")
    own_part, full_part = overage_split_tokens(
        overage_tokens=overage_tokens, tenant_tokens=tenant_tokens, total_tokens=total_tokens)
    if own_part + full_part == 0 or price == 0:
        return 0.0
    # A context of its own: the result must not depend on what the process set for another reason.
    with localcontext(Context(prec=28)):
        per_million = Decimal(str(price)) / _PER_MILLION
        cost = (Decimal(full_part) * per_million
                + Decimal(own_part) * per_million * Decimal(str(factor)))
        try:
            return float(cost.quantize(_CENTS, rounding=ROUND_HALF_UP))
        except InvalidOperation:
            raise UnreadableValue("overage amount") from None


def resolve_billing_terms(sub: Any, plan: PlanDefinition, *,
                          zero_means_plan: bool = False) -> "tuple[int, float]":
    """``(monthly_token_limit, overage_price)`` a subscription is billed on: THE precedence.

    The SUBSCRIPTION wins, because it records what this tenant agreed to: raising a catalogue price
    must not reprice an existing customer. What it does not state (``None``) comes from ``plan``.
    A ``0`` is a term like any other: an agreed price of zero is never replaced by the plan's, and an
    allowance of zero is no monthly quota, so there is nothing to be over and nothing to charge.
    ``zero_means_plan=True`` reads it as "not stated", for rows written before the fields existed;
    a tenant who negotiated a zero is then charged the plan's price."""
    limit = read_count(getattr(sub, "monthly_token_limit", None), "monthly_token_limit")
    rate = read_amount(getattr(sub, "overage_price", None), "overage_price")
    if zero_means_plan is True:
        limit, rate = limit or None, rate or None
    return (plan.monthly_token_limit if limit is None else limit,
            plan.overage_price if rate is None else rate)


@dataclass(frozen=True)
class PeriodTerms:
    """The terms one tenant's ``period`` is charged by. Nothing here is optional: a number that is
    missing cannot be taken from the catalogue of another day.

    ``overage_price=0`` is a period nothing is charged for, and the answer for one that came before the
    contract; ``monthly_token_limit=0`` is one with no monthly quota."""

    period: str
    monthly_token_limit: int
    overage_price: float
    own_key_overage_factor: float

    def __post_init__(self) -> None:
        _period_key(self.period)
        for name, value in (("monthly_token_limit", read_count(self.monthly_token_limit,
                                                               "monthly_token_limit")),
                            ("overage_price", read_amount(self.overage_price, "overage_price")),
                            ("own_key_overage_factor", read_amount(self.own_key_overage_factor,
                                                                   "own_key_overage_factor"))):
            if value is None or (name == "own_key_overage_factor" and value > 1):
                raise UnreadableValue(name)

    @classmethod
    def of(cls, sub: Any, plan: PlanDefinition, *, period: str,
           zero_means_plan: bool = False) -> "PeriodTerms":
        """The terms ``sub`` is on NOW (:func:`resolve_billing_terms`), to be written down as those of
        ``period`` while it is still the open one."""
        limit, rate = resolve_billing_terms(sub, plan, zero_means_plan=zero_means_plan)
        return cls(period, limit, rate, plan.own_key_overage_factor)


def estimate_overage_brl(monthly_tokens: int, sub: Any, *, plan: PlanDefinition,
                         tenant_tokens: int = 0, total_tokens: int = 0,
                         zero_means_plan: bool = False) -> float:
    """What :class:`OverageBiller` would charge for ``monthly_tokens`` on the terms ``sub`` states now,
    through the same arithmetic: the estimate of an OPEN period. A closed one may have run on others.
    Without the own-key counts it is the FULL price, never a discount guessed."""
    if sub is None:
        return 0.0
    used = read_whole(monthly_tokens, "monthly_tokens")
    limit, rate = resolve_billing_terms(sub, plan, zero_means_plan=zero_means_plan)
    if rate <= 0 or limit <= 0:
        return 0.0
    return discounted_overage_brl(overage_tokens=max(0, used - limit), tenant_tokens=tenant_tokens,
                                  total_tokens=total_tokens, rate=rate,
                                  own_key_factor=plan.own_key_overage_factor)


def reconcile_origin_overage(tenant_id: str, period: str, *, rollup_billable: int,
                             ledger_total: int, tenant_tokens: int) -> None:
    """Say so in the log when the two ledgers disagree. Never blocks the charge: the number of
    tokens over the allowance always comes from the period total, and this one only gives the share."""
    delta = int(ledger_total) - int(rollup_billable)
    impossible = int(tenant_tokens) > int(ledger_total)
    if delta == 0 and not impossible:
        return
    logger.log(logging.WARNING if impossible else logging.INFO,
               "event=overage_origin_reconcile tenant=%s period=%s rollup=%s ledger=%s delta=%s "
               "tenant_tokens=%s", tenant_id, period, int(rollup_billable), int(ledger_total),
               delta, int(tenant_tokens))


async def overage_origin_split(source: Any, tenant_id: str, *, period: str, rollup_billable: int,
                               since: Optional[float], own_key: str = "tenant",
                               empty_split_is_full_price: bool = False) -> "tuple[int, int]":
    """``(tokens_on_own_key, total_tokens)`` of a period.

    ``source.origin_tokens(tenant_id, period=..., since=...)`` answers ``{origin: tokens}``. The
    first number counts only usage on or after ``since`` (epoch seconds, ``None`` = the whole
    period), the instant the discount took effect; the second counts everything, so usage from
    before it pays the full price. An answer of ``None``, or a count that is missing or unusable,
    raises :class:`OriginLedgerUnavailable`. So does a split of NO tokens for a period that used
    ``rollup_billable`` of them: its rows are missing, and whose key they ran on is not known.
    ``empty_split_is_full_price=True`` returns ``(0, 0)`` for it, which bills every token at the full
    price. Unsafe: a tenant that ran on its own key then pays for the discount it did not get."""
    own_map = await source.origin_tokens(tenant_id, period=period, since=since)
    all_map = await source.origin_tokens(tenant_id, period=period)
    if own_map is None or all_map is None:
        raise OriginLedgerUnavailable("the split of usage by key is not available")
    try:
        own = read_count(own_map.get(own_key, 0), "own key tokens")
        counts = [read_count(v, "origin tokens") for v in all_map.values()]
    except UnreadableValue:
        own, counts = None, []
    if own is None or None in counts:
        raise OriginLedgerUnavailable("the split of usage by key holds an unusable count")
    total = sum(c for c in counts if c is not None)
    if total == 0 and rollup_billable > 0 and empty_split_is_full_price is not True:
        raise OriginLedgerUnavailable("the split of usage by key is empty for a period with usage")
    reconcile_origin_overage(tenant_id, period, rollup_billable=rollup_billable,
                             ledger_total=total, tenant_tokens=own)
    return own, total


# ── the biller ────────────────────────────────────────────────────────────────────────────────


class OverageMeter(Protocol):
    """What the biller reads and marks. ``claim_overage`` MUST be one conditional write: a read
    followed by a write lets two workers both charge."""

    async def bill(self, tenant_id: str, plan: Plan, *, period: str) -> Bill: ...

    async def origin_tokens(self, tenant_id: str, *, period: Optional[str] = None,
                            since: Optional[float] = None) -> "Optional[Mapping[Any, int]]": ...

    async def claim_overage(self, tenant_id: str, period: str) -> bool: ...

    async def release_overage(self, tenant_id: str, period: str) -> None: ...


class InvoiceItemGateway(Protocol):
    """The payment provider: raise :class:`ChargeRejected` when it answered that nothing was
    created, and anything else when the outcome is not known."""

    async def create_invoice_item(self, customer_id: str, *, amount: float, currency: str,
                                  description: str, idempotency_key: str = "") -> str: ...


@dataclass(frozen=True)
class OverageCharge:
    """One charge about to be made: what its description is written from."""

    tenant_id: str
    period: str
    tokens: int
    tokens_on_own_key: int
    full_rate_tokens: int
    amount: float
    currency: str


class OverageStatus(str, Enum):
    """How one tenant's period ended."""

    CHARGED = "charged"
    REHEARSED = "rehearsed"              # ``charge`` is off: this is what would be charged
    ALREADY_BILLED = "already_billed"    # the claim was not ours
    CONFLICT = "conflict"                # the provider holds this key with other parameters
    EXEMPT = "exempt"
    NO_SUBSCRIPTION = "no_subscription"
    NO_RATE = "no_rate"                  # the plan stops at its allowance
    NO_ALLOWANCE = "no_allowance"        # no allowance is stated, so there is nothing to be over
    NO_CUSTOMER = "no_customer"
    WITHIN_ALLOWANCE = "within_allowance"
    BELOW_ONE_CENT = "below_one_cent"


@dataclass(frozen=True)
class OverageOutcome:
    """The result for one ``(tenant, period)``. ``amount`` is the money charged or rehearsed, and
    ``None`` when no amount was computed: that is not a charge of zero."""

    tenant_id: str
    period: str
    status: OverageStatus
    tokens: int = 0
    amount: Optional[float] = None
    item_id: str = ""


def overage_key(tenant_id: str, period: str) -> str:
    """The idempotency key of a period. Changing its shape forgets every charge already made."""
    return f"overage:{tenant_id}:{period}"


def is_idempotency_conflict(exc: Exception) -> bool:
    """Whether a provider refused a key first used with other parameters: that period was charged
    before, for another amount. By class name, so no payment SDK is imported to classify an error."""
    return type(exc).__name__ == "IdempotencyError"


async def default_description(charge: OverageCharge) -> str:
    """A neutral invoice line. A deployment injects its own wording and language."""
    return f"Overage {charge.period}: {charge.tokens:,} tokens"


def _period_key(period: Any) -> str:
    if not isinstance(period, str) or not _PERIOD.fullmatch(period):
        raise ValueError("a billing period is written YYYY-MM")
    return period


class OverageBiller:
    """Charges the overage of a closed period, once per ``(tenant, period)``.

    Functions the deployment owns: ``terms_of(tenant_id, period)`` answers the :class:`PeriodTerms` of
    that period, or ``None`` when it does not know them; ``customer_of(sub)`` is a subscription's
    customer id at the provider (blank = none); ``closed_period()`` the last period that can no longer
    change.

    ``exempt`` is required, and may be empty: the tenants the platform runs for itself are never
    billed and never claimed, so ending an exemption leaves the period chargeable. ``charge`` (only
    the literal ``True``) lets money move. ``own_key_since`` is when the plan's
    ``own_key_overage_factor`` took effect. ``describe(charge)`` writes the invoice line.
    ``empty_split_is_full_price`` is :func:`overage_origin_split`'s.

    ``charge_of(tenant_id, period)`` answers the item id of a charge already made, from the audit or
    from the provider (:func:`overage_key`), and ``None`` when it knows of none. It is asked when the
    claim turns out to be held already, and is required to charge: without it a run that died between
    the claim and the charge looks like a period that was billed. ``claim_proves_charge=True`` takes it
    for one. Unsafe: that money is never collected, and nobody is told.

    ``charge_at_current_terms=True`` does without ``terms_of``: every period is charged by the terms the
    subscription states today, over ``plan_of(sub)``, the :class:`PlanDefinition` it names
    (``zero_terms_mean_plan`` is :func:`resolve_billing_terms`'s). Unsafe: a tenant that moved to a
    smaller plan after the period closed is charged for usage its allowance covered, and what a tenant
    owed when its subscription was deleted is not charged and not told.

    ``release_on_unknown_outcome=True`` gives the claim back after ANY gateway failure, so the next
    run sends the charge again. If the first one had reached the provider and its idempotency key
    has expired there, the customer pays twice."""

    def __init__(self, meter: OverageMeter, subscriptions: Any, gateway: InvoiceItemGateway, *,
                 customer_of: Callable[[Any], str], closed_period: Callable[[], str],
                 exempt: Iterable[str], currency: str,
                 terms_of: "Optional[Callable[[str, str], Awaitable[Optional[PeriodTerms]]]]" = None,
                 charge_at_current_terms: bool = False,
                 plan_of: Optional[Callable[[Any], PlanDefinition]] = None,
                 charge: bool = False, own_key_since: Optional[float] = None,
                 describe: Callable[[OverageCharge], Awaitable[str]] = default_description,
                 audit: Optional[Callable[[str, str, str, dict], Awaitable[Any]]] = None,
                 zero_terms_mean_plan: bool = False, release_on_unknown_outcome: bool = False,
                 empty_split_is_full_price: bool = False,
                 charge_of: "Optional[Callable[[str, str], Awaitable[Optional[str]]]]" = None,
                 claim_proves_charge: bool = False,
                 is_conflict: Callable[[Exception], bool] = is_idempotency_conflict) -> None:
        if charge_at_current_terms is True:
            if plan_of is None or terms_of is not None:
                raise TypeError("charge_at_current_terms reads plan_of, and no terms_of")
        elif terms_of is None or plan_of is not None or zero_terms_mean_plan is True:
            raise TypeError("terms_of is required, and plan_of and zero_terms_mean_plan go with "
                            "charge_at_current_terms=True")
        if charge is True and (charge_of is None) is not (claim_proves_charge is True):
            raise TypeError("charge_of is required to charge, or claim_proves_charge=True in its place")
        self._charge_of = charge_of
        self._terms_of = terms_of
        self._meter = meter
        self._subs = subscriptions
        self._gateway = gateway
        self._plan_of = plan_of
        self._customer_of = customer_of
        self._closed_period = closed_period
        self._exempt = named_set(exempt, "exempt")
        if not isinstance(currency, str) or not currency.strip():
            raise ValueError("currency is required")
        self._currency = currency
        self._charge = charge is True
        self._own_key_since = own_key_since
        self._describe = describe
        self._audit = audit
        self._zero_terms_mean_plan = zero_terms_mean_plan is True
        self._release_on_unknown = release_on_unknown_outcome is True
        self._empty_split_is_full_price = empty_split_is_full_price is True
        self._is_conflict = is_conflict

    async def bill_tenant(self, tenant_id: str, *, period: str = "",
                          charge_open_period: bool = False) -> float:
        """:meth:`settle`, reduced to the money that moved: ``0.0`` for every other outcome."""
        outcome = await self.settle(tenant_id, period=period, charge_open_period=charge_open_period)
        return (outcome.amount or 0.0) if outcome.status is OverageStatus.CHARGED else 0.0

    async def settle(self, tenant_id: str, *, period: str = "",
                     charge_open_period: bool = False) -> OverageOutcome:
        """Charge one tenant's overage for ``period`` (default: the last closed one).

        Business reasons to charge nothing are outcomes. A read that failed, a number that is not
        one and a rejected charge RAISE with the period still chargeable; :class:`OverageUnsettled`
        raises with it claimed. A tenant whose subscription was deleted still owes what the terms of the
        period say: :class:`ContractGone`. With no terms either, nothing says that it owed.
        ``charge_open_period`` (only the literal ``True``) lets a period that
        is still accruing be charged: whatever is used after that moment is then never billed."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required")
        period = self._period_to_settle(period, charge_open_period)

        def ended(status: OverageStatus, **kw: Any) -> OverageOutcome:
            return OverageOutcome(tenant_id, period, status, **kw)

        if tenant_id in self._exempt:
            logger.info("event=overage_skip_platform_tenant tenant=%s period=%s", tenant_id, period)
            return ended(OverageStatus.EXEMPT)
        sub = await self._subs.get(tenant_id) if self._subs is not None else None
        terms = await self._period_terms(sub, tenant_id, period)
        if terms is None:
            return ended(OverageStatus.NO_SUBSCRIPTION)
        limit, rate = terms.monthly_token_limit, terms.overage_price
        if rate <= 0:
            return ended(OverageStatus.NO_RATE)
        customer_id = "" if sub is None else str(self._customer_of(sub) or "").strip()
        if sub is not None and not customer_id:
            logger.warning("event=overage_skip_no_customer tenant=%s period=%s", tenant_id, period)
            return ended(OverageStatus.NO_CUSTOMER)
        if limit <= 0:
            logger.warning("event=overage_skip_no_allowance tenant=%s period=%s", tenant_id, period)
            return ended(OverageStatus.NO_ALLOWANCE)

        # The amount, the terms and the claim are of the same period.
        bill = await self._meter.bill(
            tenant_id, Plan(name=period, monthly_token_limit=limit, overage_price=rate), period=period)
        tokens = read_count(getattr(bill, "overage_tokens", None), "overage_tokens")
        if tokens is None:
            raise UnreadableValue("overage_tokens")
        if tokens == 0:
            return ended(OverageStatus.WITHIN_ALLOWANCE)
        own, total = await self._own_key_share(tenant_id, terms, billable=limit + tokens)
        own_part, full_part = overage_split_tokens(
            overage_tokens=tokens, tenant_tokens=own, total_tokens=total)
        amount = discounted_overage_brl(
            overage_tokens=tokens, tenant_tokens=own, total_tokens=total, rate=rate,
            own_key_factor=terms.own_key_overage_factor)
        if amount <= 0:
            return ended(OverageStatus.BELOW_ONE_CENT, tokens=tokens)
        charge = OverageCharge(tenant_id=tenant_id, period=period, tokens=tokens,
                               tokens_on_own_key=own_part, full_rate_tokens=full_part, amount=amount,
                               currency=self._currency)
        share = min(1.0, own / total) if total > 0 else 0.0

        if sub is None:                # owed, and nobody to send it to
            return ended(OverageStatus.ALREADY_BILLED, tokens=tokens,
                         item_id=await self._charge_before_the_end(charge))
        if not self._charge:
            logger.info("event=overage_dry_run tenant=%s period=%s tokens=%d amount=%.2f - NOT "
                        "charged, NOT claimed", tenant_id, period, tokens, amount)
            await self._record(charge, "dry-run", share)
            return ended(OverageStatus.REHEARSED, tokens=tokens, amount=amount)

        # Written BEFORE the claim: a failure here must leave the period chargeable.
        description = await self._describe(charge)
        if not isinstance(description, str) or not description.strip():
            raise ValueError("the invoice line is blank")
        if await self._meter.claim_overage(tenant_id, period) is not True:
            item_id = await self._charge_behind(charge)
            logger.info("event=overage_already_billed tenant=%s period=%s", tenant_id, period)
            return ended(OverageStatus.ALREADY_BILLED, tokens=tokens, item_id=item_id)
        try:
            item_id = await self._gateway.create_invoice_item(
                customer_id, amount=amount, currency=self._currency, description=description,
                idempotency_key=overage_key(tenant_id, period))
        except Exception as exc:       # noqa: BLE001 - every branch raises or keeps the claim
            return await self._after_failure(exc, charge)
        logger.info("event=overage_billed tenant=%s period=%s tokens=%d amount=%.2f", tenant_id,
                    period, tokens, amount)
        await self._record(charge, item_id, share)
        return ended(OverageStatus.CHARGED, tokens=tokens, amount=amount, item_id=item_id)

    def _period_to_settle(self, period: str, charge_open_period: bool) -> str:
        closed = _period_key(self._closed_period())
        wanted = _period_key(period) if period else closed
        if self._charge and wanted > closed and charge_open_period is not True:
            raise PeriodNotClosed("the period is still accruing")
        return wanted

    async def _period_terms(self, sub: Any, tenant_id: str, period: str) -> Optional[PeriodTerms]:
        """The terms of the period. ``None`` is a tenant with neither a subscription nor any terms."""
        if self._terms_of is None:
            assert self._plan_of is not None         # the constructor took one or the other
            return None if sub is None else PeriodTerms.of(sub, self._plan_of(sub), period=period,
                                  zero_means_plan=self._zero_terms_mean_plan)
        terms, error = None, "-"
        try:
            terms = await self._terms_of(tenant_id, period)
            if sub is None and terms is None:
                return None
        except Exception as exc:       # noqa: BLE001 - told by class, and nothing is charged
            error = type(exc).__name__
        if not isinstance(terms, PeriodTerms) or terms.period != period:
            logger.error("event=overage_terms_unavailable tenant=%s period=%s error=%s - not charged",
                         tenant_id, period, error)
            raise PeriodTermsUnavailable("the terms of the period are not available")
        return terms

    async def _own_key_share(self, tenant_id: str, terms: PeriodTerms, *,
                             billable: int) -> "tuple[int, int]":
        period = terms.period
        if terms.own_key_overage_factor == 1:
            return 0, 0                # one price for every token: there is no split to read
        try:
            return await overage_origin_split(
                self._meter, tenant_id, period=period, rollup_billable=billable,
                since=self._own_key_since,
                empty_split_is_full_price=self._empty_split_is_full_price)
        except OriginLedgerUnavailable:
            logger.error("event=overage_origin_unavailable tenant=%s period=%s", tenant_id, period)
            raise

    async def _charge_behind(self, charge: OverageCharge) -> str:
        """The item id behind a claim that is not ours. A claim is not a charge: the run that took it may
        have died before it sent one."""
        if self._charge_of is None:
            return ""
        item_id, error = await self._known_charge(charge)
        if item_id:
            return item_id
        logger.error("event=overage_claim_without_charge tenant=%s period=%s amount=%.2f error=%s - "
                     "claimed and not known to be charged: look it up at the provider",
                     charge.tenant_id, charge.period, charge.amount, error)
        raise OverageUnsettled(charge.tenant_id, charge.period)

    async def _charge_before_the_end(self, charge: OverageCharge) -> str:
        """The item id of a period charged before its subscription was deleted."""
        item_id, error = await self._known_charge(charge)
        if item_id:
            return item_id
        logger.error("event=overage_contract_gone tenant=%s period=%s amount=%.2f error=%s - owed, no "
                     "charge is known and there is no subscription to charge: look it up at the provider",
                     charge.tenant_id, charge.period, charge.amount, error)
        raise ContractGone(charge.tenant_id, charge.period)

    async def _known_charge(self, charge: OverageCharge) -> "tuple[str, str]":
        """``(the item id "charge_of" knows, or "", the class of the error that stopped it)``."""
        if self._charge_of is None:
            return "", "-"
        try:
            item_id = await self._charge_of(charge.tenant_id, charge.period)
        except Exception as exc:       # noqa: BLE001 - told by class; not knowing is not a charge
            return "", type(exc).__name__
        return (item_id if isinstance(item_id, str) and item_id.strip() else ""), "-"

    async def _after_failure(self, exc: Exception, charge: OverageCharge) -> OverageOutcome:
        """The gateway raised with the period claimed. The claim goes back only when nothing was
        created, or by the option that says so."""
        tenant_id, period, error = charge.tenant_id, charge.period, type(exc).__name__
        rejected = isinstance(exc, ChargeRejected)
        if not rejected and self._is_conflict(exc) is True:
            logger.error("event=overage_idempotency_conflict tenant=%s period=%s amount=%.2f - "
                         "already charged with other parameters; not retrying", tenant_id, period,
                         charge.amount)
            return OverageOutcome(tenant_id, period, OverageStatus.CONFLICT, tokens=charge.tokens)
        if rejected or self._release_on_unknown:
            try:
                await self._meter.release_overage(tenant_id, period)
            except Exception as failed:  # noqa: BLE001 - the claim stays, and that has to be told
                error = f"{error},{type(failed).__name__}"
            else:
                logger.error("event=overage_charge_failed tenant=%s period=%s amount=%.2f error=%s - "
                             "the period was given back", tenant_id, period, charge.amount, error)
                raise exc
        logger.error("event=overage_unsettled tenant=%s period=%s amount=%.2f error=%s - no charge is "
                     "known and the claim stays: look it up at the provider",
                     tenant_id, period, charge.amount, error)
        raise OverageUnsettled(tenant_id, period) from None

    async def bill_all(self, tenant_ids: Iterable[str], *, period: str = "",
                       charge_open_period: bool = False) -> dict:
        """Settle every tenant once. One tenant's failure never stops the rest.

        ``{billed, failed, total, dry_run}``; a rehearsal adds ``would_bill``, ``would_total`` and
        ``would_charge``; a run that found or left a claim with no known charge, or a debt whose
        subscription is gone, adds ``unsettled``, the tenants somebody has to look up; one that could not learn the terms of a period adds
        ``terms_unavailable``, the tenants it did not charge for that. An unusable ``period`` raises
        before the first tenant."""
        if isinstance(tenant_ids, (str, bytes)):
            raise TypeError("tenant_ids takes a collection of ids, not one string")
        period = self._period_to_settle(period, charge_open_period)
        billed, failed, total = 0, 0, 0.0
        rehearsed: "list[OverageOutcome]" = []
        unsettled: "list[str]" = []
        no_terms: "list[str]" = []
        for tenant_id in dict.fromkeys(tenant_ids):
            try:
                outcome = await self.settle(tenant_id, period=period,
                                            charge_open_period=charge_open_period)
            except Exception as exc:   # noqa: BLE001 - counted, and the run goes on
                failed += 1
                if isinstance(exc, OverageUnsettled):
                    unsettled.append(tenant_id)
                if isinstance(exc, PeriodTermsUnavailable):
                    no_terms.append(tenant_id)
                logger.warning("event=overage_tenant_failed tenant=%s period=%s error=%s", tenant_id,
                               period, type(exc).__name__)
                continue
            if outcome.status is OverageStatus.CHARGED:
                billed += 1
                total += outcome.amount or 0.0
            elif outcome.status is OverageStatus.REHEARSED:
                rehearsed.append(outcome)
        out: "dict[str, Any]" = {"billed": billed, "failed": failed, "total": round(total, 2),
                                 "dry_run": not self._charge}
        if unsettled:
            out["unsettled"] = unsettled
        if no_terms:
            out["terms_unavailable"] = no_terms
        if not self._charge:
            out["would_bill"] = len(rehearsed)
            out["would_total"] = round(sum(o.amount or 0.0 for o in rehearsed), 2)
            out["would_charge"] = [{"tenant_id": o.tenant_id, "period": o.period,
                                    "tokens": o.tokens, "amount": o.amount} for o in rehearsed]
        logger.info("event=overage_run_done dry_run=%s billed=%d failed=%d total=%.2f would_bill=%d",
                    not self._charge, billed, failed, total, len(rehearsed))
        return out

    async def _record(self, charge: OverageCharge, item_id: str, share: float) -> None:
        if self._audit is None:
            return
        try:
            await self._audit(charge.tenant_id, BILLED_ACTION if self._charge else DRY_RUN_ACTION,
                              item_id, {"period": charge.period, "tokens": charge.tokens,
                                        "amount": charge.amount,
                                        "tenant_tokens": charge.tokens_on_own_key,
                                        "full_tokens": charge.full_rate_tokens,
                                        "fraction": round(share, 6)})
        except Exception as exc:       # noqa: BLE001 - audit is never fatal to billing
            logger.warning("event=overage_audit_failed tenant=%s period=%s error=%s",
                           charge.tenant_id, charge.period, type(exc).__name__)


__all__ = [
    "BILLED_ACTION", "ChargeRejected", "ContractGone", "DRY_RUN_ACTION", "InvoiceItemGateway",
    "OriginLedgerUnavailable", "OverageBiller", "OverageCharge", "OverageMeter", "OverageOutcome",
    "OverageStatus", "OverageUnsettled", "PeriodNotClosed", "PeriodTerms", "PeriodTermsUnavailable",
    "default_description", "discounted_overage_brl", "estimate_overage_brl", "is_idempotency_conflict",
    "overage_key", "overage_origin_split", "overage_split_tokens", "reconcile_origin_overage",
    "resolve_billing_terms",
]
