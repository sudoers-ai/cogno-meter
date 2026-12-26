"""The pre-turn money gate: four daily ceilings, the monthly quota, the subscription.

The decision itself is :func:`cogno_meter.evaluate_budget`, pure. This module resolves the ceilings
from the plan and the values a tenant or a contact set (:func:`effective_daily_caps`), reads the
spend from the deployment's stores, and answers with a :class:`BudgetDecision` or raises
:class:`QuotaExceededError`.

**Four outcomes.** The turn runs; or it runs ``degraded`` (the tenant's daily money ceiling was
crossed, the caller drops to its cheapest models, and a second limit still refuses); or it runs
``on_the_house`` (a turn that keeps a promise already made, on a tenant with no tokens left); or it
is refused, with a reason.

**What cannot be checked is refused.** An unreadable ledger, an unknown tenant, a contact record
that did not load, a ceiling that is not a number: each refuses with its own
:class:`UnverifiedReason`. :class:`GuardPolicy` holds the named options that loosen this, one by
one, and ``on_ledger_failure`` has no default. No option lets a NaN, an infinite, a negative, a
boolean or a textual MEASUREMENT through, and none turns a missing one into zero.

**A monthly allowance of ``0`` is no monthly quota**, as in :func:`cogno_meter.evaluate_budget`: the
gate does not stop at it, and :mod:`~cogno_meter.guard.overage` has nothing to be over. It is stated,
in the contract or in the plan. An allowance that is ABSENT is ``None``, and the plan's applies. The
daily ceilings hold in both cases.

A gate, not a reservation: two turns authorized at the same instant read the same spend. The spend
is a rolling day in the plan currency; which rows count is the ledger's to say.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Protocol, Union

from cogno_meter.budget import BudgetInputs, BudgetReason, BudgetVerdict, evaluate_budget
from cogno_meter.guard._numbers import UnreadableValue, named_set, read_amount, read_count
from cogno_meter.guard.plans import PlanCatalogue, PlanDefinition, runtime_limits

logger = logging.getLogger(__name__)

#: The key a tenant's ``settings`` and a contact's ``extra`` keep their own daily money ceiling
#: under. ``0``, absent or ``None`` = not set.
DAILY_BUDGET_KEY = "daily_budget_brl"

#: The key a tenant's ``settings`` keep the second limit under, as a multiple of the ceiling.
#: ``0`` means NO allowance past the ceiling: the reverse of :data:`DAILY_BUDGET_KEY`.
DEGRADE_MULTIPLE_KEY = "budget_degrade_multiple"

#: The audit actions of a turn that was served anyway: past its ceiling, on cheaper models, paid by
#: the tenant; and paid by the platform.
DEGRADED_ACTION = "TURN_DEGRADED_OVER_CEILING"
ON_THE_HOUSE_ACTION = "TURN_ON_THE_HOUSE"

ORIGIN_PLAN = "plan"
ORIGIN_TENANT = "tenant"
ORIGIN_IDENTITY = "identity"

#: The only verdict that degrades before it refuses. The tenant's ceiling bounds a crowd, and the
#: contact on the other end did nothing. The per-contact ceiling is an abuse stop: degrading it
#: would keep serving the abuser at a discount.
DEGRADABLE: "frozenset[BudgetReason]" = frozenset({BudgetReason.TENANT_DAILY})

# What a maintenance turn may cross. No tokens left: the platform pays. Plan stopped, tokens left:
# the tenant pays, as on any turn. A daily ceiling is in neither: somebody asked for that limit.
_SUBSIDISED = frozenset({BudgetReason.MONTHLY_TOKENS})
_RUNS_ON_TENANT_TOKENS = frozenset({BudgetReason.SUBSCRIPTION_INACTIVE,
                                    BudgetReason.SUBSCRIPTION_EXPIRED})

# How each limit is taken out of the inputs to ask about the next ones. The quota is the last.
_SET_ASIDE: "dict[BudgetReason, dict[str, Any]]" = {
    BudgetReason.TENANT_DAILY: {"tenant_daily_budget": None},
    BudgetReason.IDENTITY_DAILY: {"identity_daily_budget": None},
    BudgetReason.SUBSCRIPTION_INACTIVE: {"subscription_status": None},
    BudgetReason.SUBSCRIPTION_EXPIRED: {"subscription_status": None},
}


class TokenCapReason(str, Enum):
    """A daily TOKEN ceiling was crossed. It refuses and never degrades: on self-hosted models the
    only place left to degrade to costs money."""

    TENANT_DAILY_TOKENS = "tenant_daily_tokens"
    IDENTITY_DAILY_TOKENS = "identity_daily_tokens"


class UnverifiedReason(str, Enum):
    """No ceiling is known to be crossed; something needed to check them could not be read."""

    TENANT = "tenant_unknown"            # no tenant id, or no such tenant
    STORE = "store_unreadable"           # the tenant or the subscription store failed
    TERMS = "terms_unreadable"           # the subscription row holds something unusable
    IDENTITY = "identity_unreadable"     # the contact's record failed, or carries no id
    CEILING = "ceiling_unreadable"       # a ceiling is set and is not a usable number
    LEDGER = "ledger_unreadable"         # a spend or a token count is missing or unusable
    PENDING = "pending_unreadable"       # ``pending_tokens`` is not a count


Reason = Union[BudgetReason, TokenCapReason, UnverifiedReason]

#: The audit action of each refusal. A reason that is not here is audited as :data:`UNVERIFIED_ACTION`.
AUDIT_ACTIONS: "Mapping[Reason, str]" = {
    BudgetReason.TENANT_DAILY: "TENANT_DAILY_BUDGET_EXCEEDED",
    BudgetReason.IDENTITY_DAILY: "USER_DAILY_BUDGET_EXCEEDED",
    BudgetReason.SUBSCRIPTION_INACTIVE: "SUBSCRIPTION_INACTIVE",
    BudgetReason.SUBSCRIPTION_EXPIRED: "SUBSCRIPTION_EXPIRED",
    BudgetReason.MONTHLY_TOKENS: "TENANT_MONTHLY_TOKENS_EXCEEDED",
    TokenCapReason.TENANT_DAILY_TOKENS: "TENANT_DAILY_TOKENS_EXCEEDED",
    TokenCapReason.IDENTITY_DAILY_TOKENS: "IDENTITY_DAILY_TOKENS_EXCEEDED",
}
UNVERIFIED_ACTION = "TURN_UNVERIFIED"


class OnFailure(str, Enum):
    """What an unreadable source does to the turn that needed it."""

    REFUSE = "refuse"
    ALLOW = "allow"


@dataclass(frozen=True)
class GuardPolicy:
    """How the guard treats what it cannot check. Every default is the strict reading.

    * ``on_ledger_failure`` (required): a spend or token count that could not be read, because the
      store raised or is not wired. ``ALLOW`` serves the turn WITHOUT that ceiling, so an outage of
      the ledger lifts every limit at once. An answer that is not a number is refused even so.
    * ``on_identity_failure``: the contact's record raised, or the identity carries no id. ``ALLOW``
      drops the contact's money ceiling for the turn where the plan lets a contact raise it, and
      keeps the plan's where it does not.
    * ``without_contact_records``: ``True`` accepts a guard with no ``identities`` store. A ceiling
      saved on a contact's own record is then never applied: the contact is held to the one the
      identity at hand carries, or to the plan's.
    * ``on_unknown_tenant``: ``ALLOW`` serves a turn that belongs to nobody, on the fallback plan's
      limits and with no ceiling.
    * ``raise_store_errors``: ``True`` lets the exception of the tenant or subscription store out
      unchanged, instead of refusing by name. Its text is the store's and may carry data.
    * ``lenient_records``: ``True`` reads settings, contact records and subscription rows the way
      ``float()`` does: numeric text counts, a boolean is 0 or 1, and text that is no number or a
      negative counts as NOT SET, so a mistyped ceiling silently is no ceiling. NaN and infinity
      are refused even so.
    * ``zero_terms_mean_plan``: ``True`` reads a ``0`` in the contract as "not stated" and takes the
      plan's value, for a store that writes ``0`` where nobody stated anything
      (:class:`cogno_meter.Subscription` says ``None`` there). A negotiated ``0`` is then lost.
    * ``clamp_excluded_spend``: ``True`` lets an excluded amount larger than the whole spend bring it
      to zero. By default a sum that disagrees with its own total excludes nothing.
    * ``waived_limit_hides_ceiling``: ``True`` looks at one crossed limit per turn. When it is one
      this turn is let through (the quota of an exempt tenant; a stopped plan or an empty quota on a
      maintenance turn), the tenant's daily ceiling crossed on the same turn is then not applied.
    * ``degrade_multiple``: the second limit of a tenant that set none, as a multiple of the crossed
      ceiling. ``1.0`` refuses at the ceiling.
    * ``highest_degrade_multiple``: the most a tenant's own setting may ask for; ``None`` = no more
      than ``degrade_multiple``, so a setting can only be stricter. A higher value lets a tenant
      stretch a ceiling its plan fixed.
    """

    on_ledger_failure: OnFailure
    on_identity_failure: OnFailure = OnFailure.REFUSE
    without_contact_records: bool = False
    on_unknown_tenant: OnFailure = OnFailure.REFUSE
    raise_store_errors: bool = False
    lenient_records: bool = False
    zero_terms_mean_plan: bool = False
    clamp_excluded_spend: bool = False
    waived_limit_hides_ceiling: bool = False
    degrade_multiple: float = 1.0
    highest_degrade_multiple: Optional[float] = None

    def __post_init__(self) -> None:
        for name in ("on_ledger_failure", "on_identity_failure", "on_unknown_tenant"):
            if not isinstance(getattr(self, name), OnFailure):
                raise TypeError(f"{name} must be an OnFailure")
        for name in ("without_contact_records", "raise_store_errors", "lenient_records",
                     "zero_terms_mean_plan", "clamp_excluded_spend", "waived_limit_hides_ceiling"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be True or False")
        if read_amount(self.degrade_multiple, "degrade_multiple") is None:
            raise UnreadableValue("degrade_multiple")
        read_amount(self.highest_degrade_multiple, "highest_degrade_multiple")


# ── the four ceilings ─────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DailyCap:
    """One resolved daily ceiling: ``value`` (``None`` = none), the ``origin`` it came from, and
    whether it is ``fixed`` (it cannot be raised above the plan). ``fixed`` is display metadata and
    does not count in a comparison."""

    value: Optional[float]
    origin: str
    fixed: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class DailyCaps:
    """The four daily ceilings a turn is measured against."""

    tenant_brl: DailyCap
    identity_brl: DailyCap
    tenant_tokens: DailyCap
    identity_tokens: DailyCap

    def as_public(self) -> dict:
        """``{axis: {value, origin, fixed}}``: what a settings screen shows, from the same
        resolution the gate enforces."""
        def one(cap: DailyCap) -> dict:
            return {"value": cap.value, "origin": cap.origin, "fixed": cap.fixed}
        return {"tenant_brl": one(self.tenant_brl), "identity_brl": one(self.identity_brl),
                "tenant_tokens": one(self.tenant_tokens),
                "identity_tokens": one(self.identity_tokens)}


def _resolve_money_cap(plan_value: Optional[float], own_value: Optional[float], *, fixed: bool,
                       own_origin: str) -> DailyCap:
    """The plan's floor against the tenant's or contact's own value. No own value: the plan's. No
    plan value: the own one. Fixed and higher than the plan: the plan's, also for a value written
    before the plan changed. Otherwise the own one."""
    plan_v = plan_value if plan_value is not None and plan_value > 0 else None
    own_v = own_value if own_value is not None and own_value > 0 else None
    if own_v is None:
        return DailyCap(plan_v, ORIGIN_PLAN, fixed)
    if plan_v is not None and fixed and own_v > plan_v:
        return DailyCap(plan_v, ORIGIN_PLAN, fixed)
    return DailyCap(own_v, own_origin, fixed)


def _own_budget(record: Any, name: str, *, lenient: bool) -> Optional[float]:
    if isinstance(record, Mapping):
        return read_amount(record.get(DAILY_BUDGET_KEY), name, lenient=lenient)
    if record is not None and lenient is not True:
        raise UnreadableValue(name)
    return None


def _token_ceiling(cap: Optional[int]) -> DailyCap:
    return DailyCap(None if cap is None else float(cap), ORIGIN_PLAN, cap is not None)


def effective_daily_caps(plan: PlanDefinition, tenant_settings: Any, identity_extra: Any, *,
                         monthly_token_limit: Optional[int] = None, platform_owned: bool = False,
                         lenient: bool = False) -> DailyCaps:
    """THE one reader of the four daily ceilings. Pure, resolved at every read, never stored.

    The plan is the floor; :data:`DAILY_BUDGET_KEY` in the tenant's settings and in the contact's
    record overrides it where the plan allows. The token ceilings are a share of the monthly quota:
    ``monthly_token_limit`` is the one the contract states, and the plan's when absent or ``0``.

    ``platform_owned`` (only the literal ``True``) drops the PLAN's ceilings, for a tenant the
    platform runs for itself; the tenant's own saved value still stands.

    Raises :class:`UnreadableValue` when an own value is set and is not a usable number: the caller
    cannot tell a lower ceiling from a higher one, so it must not go on without it. ``lenient`` is
    :attr:`GuardPolicy.lenient_records`."""
    own_tenant = _own_budget(tenant_settings, "tenant daily budget", lenient=lenient)
    own_identity = _own_budget(identity_extra, "contact daily budget", lenient=lenient)
    if platform_owned is True:
        none = DailyCap(None, ORIGIN_PLAN, False)
        return DailyCaps(
            tenant_brl=_resolve_money_cap(None, own_tenant, fixed=False, own_origin=ORIGIN_TENANT),
            identity_brl=_resolve_money_cap(None, own_identity, fixed=False,
                                            own_origin=ORIGIN_IDENTITY),
            tenant_tokens=none, identity_tokens=none)
    return DailyCaps(
        tenant_brl=_resolve_money_cap(plan.daily_budget_brl, own_tenant,
                                      fixed=plan.daily_caps_fixed, own_origin=ORIGIN_TENANT),
        identity_brl=_resolve_money_cap(plan.identity_daily_budget_brl, own_identity,
                                        fixed=plan.identity_daily_caps_fixed,
                                        own_origin=ORIGIN_IDENTITY),
        tenant_tokens=_token_ceiling(plan.daily_token_cap(monthly_token_limit)),
        identity_tokens=_token_ceiling(plan.identity_daily_token_cap(monthly_token_limit)))


# ── the second limit ──────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DegradeBound:
    """The arithmetic of the second limit: what was crossed, and how far the turn may still go."""

    reason: str
    ceiling: float
    spend: float
    multiple: float

    @property
    def limit(self) -> float:
        """The spend at which the guard refuses again. The ceiling itself when the multiple is
        ``<= 1``, is not a usable number, or would take the limit to infinity."""
        try:
            multiple = read_amount(self.multiple, "multiple") or 1.0
        except UnreadableValue:
            multiple = 1.0
        limit = self.ceiling * max(1.0, multiple)
        return limit if math.isfinite(limit) else self.ceiling

    @property
    def allowance(self) -> float:
        """How much may be spent PAST the ceiling before the refusal comes back. Never negative."""
        return max(0.0, self.limit - self.ceiling)

    @property
    def exhausted(self) -> bool:
        """``True`` = refuse. Anything that is not a spend below the limit is exhausted, NaN too."""
        return not self.spend < self.limit


def degrade_multiple(settings: Any, *, default: float = 1.0, highest: Optional[float] = None,
                     lenient: bool = False) -> float:
    """The tenant's second limit, as a multiple of its ceiling. Never raises.

    Not set: ``default``. Set to a number: that number, never above ``highest`` (``None`` = never
    above ``default``); ``0`` allows nothing past the ceiling. Set and unusable: ``1.0``, the hard
    stop. ``lenient`` reads numeric text, and reads other text and booleans as not set."""
    raw = settings.get(DEGRADE_MULTIPLE_KEY) if isinstance(settings, Mapping) else None
    try:
        usual = read_amount(default, "default")
        most = read_amount(highest, "highest")
        if lenient is True and isinstance(raw, bool):
            raw = None
        value = read_amount(raw, DEGRADE_MULTIPLE_KEY, lenient=lenient)
    except UnreadableValue:
        return 1.0
    if usual is None:
        usual = 1.0
    return usual if value is None else min(value, usual if most is None else most)


def degrade_bound(reason: Reason, numbers: "Mapping[BudgetReason, tuple[Optional[float], float]]",
                  *, multiple: float) -> Optional[DegradeBound]:
    """The second limit of a refusal, or ``None`` when that refusal has none. Pure.

    ``numbers`` holds ``(ceiling, spend)`` PER REASON, so a verdict is never measured against
    another one's figures: a reason that became degradable without its numbers refuses."""
    pair = numbers.get(reason) if isinstance(reason, BudgetReason) and reason in DEGRADABLE else None
    if pair is None or pair[0] is None or not pair[0] > 0:
        return None
    return DegradeBound(reason=reason.value, ceiling=float(pair[0]), spend=float(pair[1]),
                        multiple=multiple)


# ── the gate ──────────────────────────────────────────────────────────────────────────────────

_LIMIT_TEXT = "The usage limit was reached, so this request was not served."
_SUBSCRIPTION_TEXT = "The subscription is not active, so this request was not served."
_UNVERIFIED_TEXT = "The usage limit could not be checked, so this request was not served."


def default_text(reason: Reason) -> str:
    """The neutral English reply to a refused turn. A deployment injects its own wording."""
    if isinstance(reason, UnverifiedReason):
        return _UNVERIFIED_TEXT
    return _SUBSCRIPTION_TEXT if reason in _RUNS_ON_TENANT_TOKENS else _LIMIT_TEXT


class QuotaExceededError(Exception):
    """The turn is refused. ``message`` is the text to send back; ``reason`` says why: a
    :class:`~cogno_meter.BudgetReason`, a :class:`TokenCapReason` or an :class:`UnverifiedReason`."""

    def __init__(self, message: str, reason: Optional[Reason] = None) -> None:
        self.message = message
        self.reason = reason
        super().__init__(message)


@dataclass
class BudgetDecision:
    """An authorized turn. ``plan_limits`` are the limits to run it under; ``warnings`` the notices
    of a ceiling 80% spent."""

    plan_limits: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    #: The PLATFORM pays: a maintenance turn on a tenant with no tokens left. Run it on the
    #: platform's default models. ``subsidy_reason`` is what would have refused it.
    on_the_house: bool = False
    subsidy_reason: str = ""
    #: The TENANT pays, on the cheapest models: its daily ceiling was crossed. ``degrade_message``
    #: is the refusal this turn did not get, for the caller to send if the turn cannot be answered.
    degraded: bool = False
    degrade_reason: str = ""
    degrade_message: str = ""
    degrade_bound: Optional[DegradeBound] = None


class SpendLedger(Protocol):
    """Provider spend in the plan currency and billable tokens, over the last 24 hours. A sum over
    one contact is always scoped to its tenant too: a contact id is unique only inside a tenant."""

    async def daily_spend_brl(self, *, tenant_id: str, identity_id: Optional[str]) -> float: ...

    async def daily_tokens(self, *, tenant_id: str, identity_id: Optional[str]) -> int: ...


class MonthlyUsage(Protocol):
    """Billable tokens accumulated per tenant and billing period."""

    async def total(self, tenant_id: str, period: str) -> int: ...


#: ``(tenant_id, action, target_id, details)``: recorded best-effort, never fatal.
AuditFn = Callable[[str, str, str, dict], Awaitable[Any]]


class _Unverified(Exception):
    """Internal: a check could not be made. ``cause`` is the store's own exception, if any."""

    def __init__(self, reason: UnverifiedReason, cause: Optional[Exception] = None) -> None:
        self.reason = reason
        self.cause = cause
        super().__init__(reason.value)


class BudgetGuard:
    """The gate a turn passes before it spends anything.

    Stores: ``tenants.get(tenant_id)`` (an object with ``settings``), ``subscriptions.get(...)``
    (``status``, ``monthly_token_limit``, ``overage_price``), ``identities.get(tenant_id, user_id)``
    (``extra``), ``events`` (:class:`SpendLedger`), ``usage`` (:class:`MonthlyUsage`).
    ``identities`` is required: without it a ceiling saved on a contact's record would be skipped
    with nothing to show for it. :attr:`GuardPolicy.without_contact_records` gives it up by name.

    Functions the deployment owns: ``plan_id_of(sub)`` names the LIVE plan (``sub`` is ``None``
    without a subscription), ``is_expired(sub)`` answers ``False`` for a running one, ``period()``
    is the open billing period.

    Optional: ``exempt_tenants`` run on no plan ceiling and no monthly quota; ``render(reason,
    tenant)`` writes the refusal (``tenant`` is ``None`` when it could not be read); ``audit``
    records it; ``alert(tenant_id)`` is told when a tenant spent its ceiling and the whole allowance
    past it; ``on_degraded(bound)`` is told of a turn served past one; ``excluded_spend(tenant_id,
    tenant)`` answers how much of the day's spend is not the tenant's to pay (``None`` = nothing to
    exclude); ``ignores_own_ceiling(user_id)`` is ``True`` for an id whose STORED record must not
    set a ceiling; ``digest`` turns a contact id into what a log line may carry (without it, the
    line carries no id)."""

    def __init__(self, *, tenants: Any, catalogue: PlanCatalogue, policy: GuardPolicy,
                 plan_id_of: Callable[[Any], Optional[str]], is_expired: Callable[[Any], bool],
                 period: Callable[[], str], subscriptions: Any = None,
                 events: Optional[SpendLedger] = None, usage: Optional[MonthlyUsage] = None,
                 identities: Any, exempt_tenants: Iterable[str] = (),
                 render: Optional[Callable[[Reason, Any], str]] = None,
                 audit: Optional[AuditFn] = None,
                 alert: Optional[Callable[[str], Awaitable[Any]]] = None,
                 on_degraded: Optional[Callable[[DegradeBound], Any]] = None,
                 excluded_spend: Optional[Callable[[str, Any], Awaitable[Optional[float]]]] = None,
                 ignores_own_ceiling: Optional[Callable[[str], bool]] = None,
                 digest: Optional[Callable[[str], str]] = None) -> None:
        if not isinstance(policy, GuardPolicy):
            raise TypeError("policy must be a GuardPolicy")
        if identities is None and not policy.without_contact_records:
            raise TypeError("identities is required: without it a contact's own ceiling is never "
                            "read. GuardPolicy(without_contact_records=True) accepts that")
        self._tenants = tenants
        self._subs = subscriptions
        self._events = events
        self._usage = usage
        self._identities = identities
        self._catalogue = catalogue
        self._policy = policy
        self._plan_id_of = plan_id_of
        self._is_expired = is_expired
        self._period = period
        self._exempt = named_set(exempt_tenants, "exempt_tenants")
        self._render = render
        self._audit = audit
        self._alert = alert
        self._on_degraded = on_degraded
        self._excluded_spend = excluded_spend
        self._ignores_own_ceiling = ignores_own_ceiling
        self._digest = digest

    @property
    def events(self) -> Optional[SpendLedger]:
        """The ledger this guard sums, for another ceiling that must be summed off the same one."""
        return self._events

    async def authorize_turn(self, tenant_id: str, identity: Any = None, *, ctx: Any = None,
                             maintenance: bool = False, pending_tokens: int = 0) -> BudgetDecision:
        """Whether this turn may run. Raises :class:`QuotaExceededError` when it may not.

        ``identity`` is the contact (``user_id``, ``extra``); ``None`` = nobody in particular, and
        only the tenant's ceilings apply. ``ctx.metadata["plan_limits"]`` is set when a ``ctx`` is
        given. ``maintenance`` (only the literal ``True``) marks a turn that keeps a promise already
        made: a stopped plan or an empty quota does not stop it, a daily ceiling still does.
        ``pending_tokens`` is spend about to happen and known in advance; it counts against the
        monthly quota before anything is spent."""
        ident_id = (getattr(identity, "user_id", "") or "") if identity is not None else ""
        tenant: Any = None
        try:
            tenant = await self._read(self._tenants, tenant_id) if tenant_id else None
            if tenant is None:
                if self._policy.on_unknown_tenant is not OnFailure.ALLOW:
                    raise _Unverified(UnverifiedReason.TENANT)
                decision = BudgetDecision(plan_limits=runtime_limits(self._catalogue.fallback))
            else:
                decision = await self._authorize(tenant_id, tenant, identity, ident_id,
                                                 maintenance=maintenance is True,
                                                 pending_tokens=pending_tokens)
        except _Unverified as exc:
            if (exc.cause is not None and exc.reason is UnverifiedReason.STORE
                    and self._policy.raise_store_errors):
                raise exc.cause
            reason, cause = exc.reason, "-" if exc.cause is None else type(exc.cause).__name__
        else:
            if ctx is not None and hasattr(ctx, "metadata"):
                ctx.metadata["plan_limits"] = decision.plan_limits
            return decision
        logger.warning("event=budget_unverified reason=%s error=%s - refusing", reason.value, cause)
        raise await self._refusal(reason, tenant, tenant_id=tenant_id, ident_id=ident_id,
                                  detail={"reason": reason.value})

    async def _authorize(self, tenant_id: str, tenant: Any, identity: Any, ident_id: str, *,
                         maintenance: bool, pending_tokens: Any) -> BudgetDecision:
        policy = self._policy
        exempt = tenant_id in self._exempt
        settings = getattr(tenant, "settings", None) or {}

        # The live plan and the contract come first: the token ceilings derive from the quota. A
        # tenant with no subscription is on the fallback plan, never on none.
        sub = await self._read(self._subs, tenant_id)
        plan = self._catalogue.get(self._from_sub(self._plan_id_of, sub))
        decision = BudgetDecision(plan_limits=runtime_limits(plan))
        status = self._status(sub)
        limit, rate = self._terms(sub, plan)
        pending = self._pending(pending_tokens)

        extra, identity_failed = await self._identity_extra(tenant_id, ident_id, identity)
        try:
            caps = effective_daily_caps(plan, settings, extra, monthly_token_limit=limit,
                                        platform_owned=exempt, lenient=policy.lenient_records)
        except UnreadableValue:
            raise _Unverified(UnverifiedReason.CEILING) from None
        if (identity is not None and not ident_id
                and (caps.identity_brl.value, caps.identity_tokens.value) != (None, None)
                and policy.on_identity_failure is not OnFailure.ALLOW):
            raise _Unverified(UnverifiedReason.IDENTITY)
        tenant_budget = caps.tenant_brl.value
        ident_budget = caps.identity_brl.value if ident_id else None
        if identity_failed and not caps.identity_brl.fixed:
            ident_budget = None        # ALLOW: the contact's own, unread ceiling may be higher

        await self._enforce_token_ceilings(tenant_id, ident_id, caps, tenant)

        tenant_spend = 0.0
        if tenant_budget is not None:
            measured = await self._daily_spend(tenant_id, None)
            if measured is None:
                tenant_budget = None
            else:
                tenant_spend = await self._without_excluded(tenant_id, tenant, measured)
        ident_spend = 0.0
        if ident_budget is not None:
            measured = await self._daily_spend(tenant_id, ident_id)
            if measured is None:
                ident_budget = None
            else:
                ident_spend = measured

        used = (await self._monthly_tokens(tenant_id) or 0) if limit > 0 else 0
        inputs = BudgetInputs(
            tenant_daily_budget=tenant_budget, tenant_daily_spend=tenant_spend,
            identity_daily_budget=ident_budget, identity_daily_spend=ident_spend,
            subscription_status=status,
            subscription_expired=(sub is not None
                                  and self._from_sub(self._is_expired, sub) is not False),
            monthly_token_limit=limit, monthly_tokens_used=used + pending, overage_price=rate,
            plan_limits=decision.plan_limits)
        verdict, crossed = self._crossed(inputs)
        if policy.waived_limit_hides_ceiling and len(crossed) > 1:
            crossed = crossed[1:2] if crossed[0].reason is BudgetReason.TENANT_DAILY else crossed[:1]
        verdict = crossed[-1] if crossed else verdict
        decision.warnings = verdict.warnings

        binding: "list[BudgetReason]" = []
        subsidy: Optional[BudgetReason] = None
        for reason in [v.reason for v in crossed if v.reason is not None]:
            if reason is BudgetReason.MONTHLY_TOKENS and exempt:
                logger.info("event=budget_quota_exempt - monthly quota not enforced on this tenant")
            elif maintenance and reason in _SUBSIDISED:
                subsidy = reason
            elif maintenance and reason in _RUNS_ON_TENANT_TOKENS:
                logger.info("event=budget_maintenance_despite_plan reason=%s - the plan is stopped, "
                            "the turn is not", reason.value)
            else:
                binding.append(reason)
        if binding:
            # The strictest one speaks: a ceiling that degrades never hides a limit that refuses.
            reason = next((r for r in binding if r not in DEGRADABLE), binding[0])
            bound = degrade_bound(
                reason, {BudgetReason.TENANT_DAILY: (tenant_budget, tenant_spend)},
                multiple=degrade_multiple(settings, default=policy.degrade_multiple,
                                          highest=policy.highest_degrade_multiple,
                                          lenient=policy.lenient_records))
            if bound is None or bound.exhausted:
                raise await self._refusal_past(reason, bound, tenant, tenant_id=tenant_id,
                                               ident_id=ident_id)
            decision.degraded = True
            decision.degrade_reason = reason.value
            decision.degrade_bound = bound
            decision.degrade_message = self._text(reason, tenant)
            await self._serve_over_ceiling(bound, tenant_id=tenant_id, ident_id=ident_id)
        if subsidy is not None:
            decision.on_the_house = True
            decision.subsidy_reason = subsidy.value
            await self._record(tenant_id, ident_id, ON_THE_HOUSE_ACTION, {"reason": subsidy.value})
            logger.info("event=budget_on_the_house reason=%s - maintenance turn on the platform's "
                        "default models", subsidy.value)
        for signal in verdict.warnings:
            logger.warning("event=budget_warn signal=%s", signal)
        return decision

    @staticmethod
    def _crossed(inputs: BudgetInputs) -> "tuple[BudgetVerdict, list[BudgetVerdict]]":
        """``(the verdict once every crossed limit is set aside, one verdict per crossed limit)``.

        The pure decision stops at the first limit it finds crossed. A limit that does not bind this
        turn must not hide the ones after it, nor the ceiling before it, so each is set aside and the
        rest asked again."""
        crossed: "list[BudgetVerdict]" = []
        while True:
            verdict = evaluate_budget(inputs)
            if verdict.reason is None:
                return verdict, crossed
            crossed.append(verdict)
            if verdict.reason not in _SET_ASIDE:
                return verdict, crossed
            inputs = replace(inputs, **_SET_ASIDE[verdict.reason])

    # ── refusing, and serving past a ceiling ──────────────────────────────────────────────────
    async def _refusal(self, reason: Reason, tenant: Any, *, tenant_id: str, ident_id: str,
                       detail: dict) -> QuotaExceededError:
        """Audit the refusal and build it. Nothing here can turn it into an authorization."""
        await self._record(tenant_id, ident_id, AUDIT_ACTIONS.get(reason, UNVERIFIED_ACTION), detail)
        return QuotaExceededError(self._text(reason, tenant), reason=reason)

    async def _refusal_past(self, reason: BudgetReason, bound: Optional[DegradeBound], tenant: Any,
                            *, tenant_id: str, ident_id: str) -> QuotaExceededError:
        detail: dict = {"reason": reason.value}
        if bound is not None:
            # The numbers tell "the ceiling was crossed" from "and its whole allowance too".
            detail.update(bound_exhausted=True, ceiling=round(bound.ceiling, 4),
                          limit=round(bound.limit, 4), spend=round(bound.spend, 4))
            logger.warning("event=budget_degrade_exhausted reason=%s spend=%.4f limit=%.4f - the "
                           "ceiling and its allowance are spent; refusing",
                           reason.value, bound.spend, bound.limit)
            if self._alert is not None:
                try:
                    await self._alert(tenant_id)
                except Exception as exc:   # noqa: BLE001 - the refusal does not wait for the alert
                    logger.warning("event=budget_hook_failed hook=alert error=%s",
                                   type(exc).__name__)
        return await self._refusal(reason, tenant, tenant_id=tenant_id, ident_id=ident_id,
                                   detail=detail)

    async def _serve_over_ceiling(self, bound: DegradeBound, *, tenant_id: str,
                                  ident_id: str) -> None:
        """Record a turn SERVED past a crossed ceiling: to the caller, the audit and the log."""
        if self._on_degraded is not None:
            try:
                self._on_degraded(bound)
            except Exception as exc:   # noqa: BLE001 - a recorder never costs the turn
                logger.warning("event=budget_hook_failed hook=on_degraded error=%s",
                               type(exc).__name__)
        await self._record(tenant_id, ident_id, DEGRADED_ACTION, {
            "reason": bound.reason, "ceiling": round(bound.ceiling, 4),
            "spend": round(bound.spend, 4), "limit": round(bound.limit, 4),
            "allowance": round(bound.allowance, 4)})
        logger.warning("event=budget_degraded_over_ceiling reason=%s spend=%.4f ceiling=%.4f "
                       "limit=%.4f - answering on the cheapest models", bound.reason, bound.spend,
                       bound.ceiling, bound.limit)

    def _text(self, reason: Reason, tenant: Any) -> str:
        if self._render is not None:
            try:
                text = self._render(reason, tenant)
                if isinstance(text, str) and text.strip():
                    return text
                logger.warning("event=budget_hook_failed hook=render error=blank")
            except Exception as exc:   # noqa: BLE001 - a wording bug never changes the verdict
                logger.warning("event=budget_hook_failed hook=render error=%s", type(exc).__name__)
        return default_text(reason)

    async def _record(self, tenant_id: str, target_id: str, action: str, details: dict) -> None:
        if self._audit is None:
            return
        try:
            await self._audit(tenant_id, action, target_id, details)
        except Exception as exc:       # noqa: BLE001 - audit is best-effort
            logger.warning("event=budget_audit_failed action=%s error=%s", action,
                           type(exc).__name__)

    # ── the contract ──────────────────────────────────────────────────────────────────────────
    @staticmethod
    async def _read(store: Any, tenant_id: str) -> Any:
        if store is None:
            return None
        try:
            return await store.get(tenant_id)
        except Exception as exc:       # noqa: BLE001 - refused by name, or raised by option
            raise _Unverified(UnverifiedReason.STORE, exc) from None

    @staticmethod
    def _from_sub(question: Callable[[Any], Any], sub: Any) -> Any:
        try:
            return question(sub)
        except Exception as exc:       # noqa: BLE001 - an unanswered question is not a yes
            raise _Unverified(UnverifiedReason.TERMS, exc) from None

    def _status(self, sub: Any) -> Optional[str]:
        lenient = self._policy.lenient_records
        status = getattr(sub, "status", None)
        if sub is None or (status is None and lenient):
            return None
        if not isinstance(status, str) or not (status.strip() or lenient):
            raise _Unverified(UnverifiedReason.TERMS)
        return status

    def _terms(self, sub: Any, plan: PlanDefinition) -> "tuple[int, float]":
        """``(monthly quota, overage price)``. The price is read only as a PERMISSION: a positive
        one lets a plan run past its quota, and the invoice computes the money elsewhere.

        ``0`` is no quota and ``None`` is a quota nobody stated. A negative one, which only a lenient
        reading lets this far, is not stated either: it must not end as "no quota"."""
        lenient = self._policy.lenient_records
        try:
            limit = read_count(getattr(sub, "monthly_token_limit", None), "monthly_token_limit",
                               lenient=lenient)
            rate = read_amount(getattr(sub, "overage_price", None), "overage_price", lenient=lenient)
        except UnreadableValue:
            raise _Unverified(UnverifiedReason.TERMS) from None
        limit = None if limit is not None and limit < 0 else limit
        rate = None if rate is not None and rate < 0 else rate
        zero_is_unset = self._policy.zero_terms_mean_plan
        if limit is None or (zero_is_unset and limit <= 0):
            # A row that states no allowance is not complete enough to grant a permission, and is
            # enough to refuse one: an agreed price of zero is never billed, so the plan's price does
            # not let the turn past the quota.
            agreed_free = rate == 0 and not zero_is_unset
            return plan.monthly_token_limit, 0.0 if agreed_free else plan.overage_price
        if rate is None or (zero_is_unset and rate <= 0):
            rate = plan.overage_price
        return limit, rate

    def _pending(self, pending_tokens: Any) -> int:
        lenient = self._policy.lenient_records
        try:
            pending = read_count(pending_tokens, "pending_tokens", lenient=lenient)
        except UnreadableValue:
            raise _Unverified(UnverifiedReason.PENDING) from None
        if pending is None and not lenient:
            raise _Unverified(UnverifiedReason.PENDING)
        return max(0, pending or 0)

    # ── the contact ───────────────────────────────────────────────────────────────────────────
    async def _identity_extra(self, tenant_id: str, ident_id: str,
                              identity: Any) -> "tuple[Any, bool]":
        """``(the contact's record, whether reading it failed)``. The store is read only when the
        identity at hand does not already carry a ceiling."""
        extra = getattr(identity, "extra", None) or {}
        if not ident_id or self._identities is None:
            return extra, False
        try:
            if _own_budget(extra, "contact daily budget",
                           lenient=self._policy.lenient_records) is not None:
                return extra, False
        except UnreadableValue:
            return extra, False                    # the caps reader refuses it
        try:
            if self._ignores_own_ceiling is not None and self._ignores_own_ceiling(ident_id) is True:
                return extra, False
            record = await self._identities.get(tenant_id, ident_id)
        except Exception as exc:       # noqa: BLE001 - the id is personal data: class and digest only
            logger.warning("event=budget_identity_error user=%s error=%s", self._id_for_log(ident_id),
                           type(exc).__name__)
            if self._policy.on_identity_failure is not OnFailure.ALLOW:
                raise _Unverified(UnverifiedReason.IDENTITY) from None
            return extra, True
        return getattr(record, "extra", None) or {}, False

    def _id_for_log(self, ident_id: str) -> str:
        try:
            return "-" if self._digest is None else str(self._digest(ident_id))
        except Exception:              # noqa: BLE001 - no digest, no id
            return "-"

    # ── the ledger ────────────────────────────────────────────────────────────────────────────
    async def _measure(self, query: "Callable[[], Awaitable[Any]]", what: str, *,
                       count: bool) -> Optional[float]:
        """One measurement, or ``None`` when the store failed and the policy goes on without it.

        A store that FAILED (it raised, or is not wired) follows the policy. An ANSWER that is not a
        usable number (``None``, NaN, infinite, negative, boolean, text) is refused whatever the
        policy says: it is not a spend of zero."""
        try:
            raw = await query()
        except Exception as exc:       # noqa: BLE001 - the class only: the text is the store's
            refused = self._policy.on_ledger_failure is not OnFailure.ALLOW
            logger.warning("event=budget_ledger_error measure=%s error=%s refused=%s", what,
                           type(exc).__name__, refused)
            if refused:
                raise _Unverified(UnverifiedReason.LEDGER) from None
            return None
        value: Optional[float] = None
        try:
            value = read_count(raw, what) if count else read_amount(raw, what)
        except UnreadableValue:
            pass
        if value is None:
            logger.warning("event=budget_ledger_error measure=%s error=unusable refused=True", what)
            raise _Unverified(UnverifiedReason.LEDGER)
        return value

    async def _daily_spend(self, tenant_id: str, ident_id: Optional[str]) -> Optional[float]:
        events: Any = self._events
        return await self._measure(
            lambda: events.daily_spend_brl(tenant_id=tenant_id, identity_id=ident_id),
            "daily_spend", count=False)

    async def _daily_tokens(self, tenant_id: str, ident_id: Optional[str]) -> Optional[float]:
        events: Any = self._events
        return await self._measure(
            lambda: events.daily_tokens(tenant_id=tenant_id, identity_id=ident_id),
            "daily_tokens", count=True)

    async def _monthly_tokens(self, tenant_id: str) -> Optional[int]:
        usage: Any = self._usage

        async def query() -> Any:
            period = self._period()
            if not isinstance(period, str) or not period.strip():
                raise ValueError("no billing period")
            return await usage.total(tenant_id, period)
        used = await self._measure(query, "monthly_tokens", count=True)
        return None if used is None else int(used)

    async def _without_excluded(self, tenant_id: str, tenant: Any, spend: float) -> float:
        """``spend`` minus the part that is not the tenant's to pay. Excludes nothing whenever the
        answer is missing or unusable: an error never grants an allowance."""
        if self._excluded_spend is None:
            return spend
        try:
            excluded = read_amount(await self._excluded_spend(tenant_id, tenant), "excluded spend")
        except Exception as exc:       # noqa: BLE001 - see above
            logger.warning("event=budget_excluded_spend_error error=%s - excluding nothing",
                           type(exc).__name__)
            return spend
        if not excluded:
            return spend
        if excluded > spend and not self._policy.clamp_excluded_spend:
            logger.warning("event=budget_excluded_spend_error error=larger_than_total - excluding "
                           "nothing")
            return spend
        logger.info("event=budget_spend_excluded amount=%.4f", excluded)
        return max(0.0, spend - excluded)

    async def _enforce_token_ceilings(self, tenant_id: str, ident_id: str, caps: DailyCaps,
                                      tenant: Any) -> None:
        """The two daily token ceilings, the tenant's first. Each count is read only when its
        ceiling exists."""
        for cap, reason, who in (
                (caps.tenant_tokens.value, TokenCapReason.TENANT_DAILY_TOKENS, None),
                (caps.identity_tokens.value, TokenCapReason.IDENTITY_DAILY_TOKENS, ident_id)):
            if cap is None or who == "":
                continue
            used = await self._daily_tokens(tenant_id, who)
            if used is not None and used >= cap:
                logger.warning("event=budget_token_ceiling reason=%s used=%d cap=%d - refusing",
                               reason.value, used, cap)
                raise await self._refusal(reason, tenant, tenant_id=tenant_id, ident_id=ident_id,
                                          detail={"reason": reason.value, "used": int(used),
                                                  "cap": int(cap)})


__all__ = [
    "AUDIT_ACTIONS", "AuditFn", "BudgetDecision", "BudgetGuard", "DAILY_BUDGET_KEY", "DEGRADABLE",
    "DEGRADED_ACTION", "DEGRADE_MULTIPLE_KEY", "DailyCap", "DailyCaps", "DegradeBound",
    "GuardPolicy", "MonthlyUsage", "ON_THE_HOUSE_ACTION", "OnFailure", "ORIGIN_IDENTITY",
    "ORIGIN_PLAN", "ORIGIN_TENANT", "QuotaExceededError", "Reason", "SpendLedger", "TokenCapReason",
    "UNVERIFIED_ACTION", "UnverifiedReason", "default_text", "degrade_bound", "degrade_multiple",
    "effective_daily_caps",
]
