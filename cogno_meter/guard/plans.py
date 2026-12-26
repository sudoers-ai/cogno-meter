"""Plan definitions: the limits, prices and capability flags of one tier.

The values are the deployment's. This module owns the SHAPE of a plan, the arithmetic of the daily
token share, the lookup with a declared fallback and the one premium predicate.

A plan is refused at construction when a number in it is not one (NaN, infinity, a negative, a
boolean, a string), so a damaged catalogue stops the process at start instead of lifting a ceiling
later. Every ceiling field is required: a plan with no ceiling says ``0``, it does not omit it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from cogno_meter.guard._numbers import UnreadableValue, named_set, read_amount, read_count
from cogno_meter.types import Plan

_COUNTS = ("monthly_token_limit", "max_identities", "max_fc_steps", "max_fc_tokens",
           "max_mcp_iterations", "max_self_corrections", "max_agent_documents",
           "identity_daily_token_floor")
_AMOUNTS = ("price_brl", "overage_price", "daily_budget_brl", "identity_daily_budget_brl")
_SHARES = ("daily_token_cap_pct", "identity_daily_token_cap_pct", "own_key_overage_factor")
_FLAGS = ("is_premium", "is_multi_persona", "has_cron_jobs", "has_cloud_audio", "has_custom_smtp",
          "has_custom_models", "has_human_handoff", "has_proactive_chat", "has_groups",
          "daily_caps_fixed", "identity_daily_caps_fixed", "allow_escalation")


def token_cap(pct: float, monthly_token_limit: int, *, floor: int = 0) -> Optional[int]:
    """A daily token ceiling: ``pct`` of the monthly quota, lifted to ``floor`` when below it.

    ``None`` when ``pct`` is ``0`` (the plan sets no such ceiling); a ``floor`` never creates one.
    Rounded DOWN, so the ceiling never exceeds the stated share, and never below ``1``: a share so
    small that it rounds to zero is still a ceiling. A share of NO quota has no answer and raises.
    """
    share = read_amount(pct, "daily token share")
    quota = read_count(monthly_token_limit, "monthly_token_limit")
    lowest = read_count(floor, "daily token floor")
    if share is None or lowest is None:
        raise UnreadableValue("daily token share")
    if share == 0:
        return None
    if not quota:
        raise UnreadableValue("monthly_token_limit")
    return max(lowest, int(pct * quota), 1)


@dataclass(frozen=True, kw_only=True)
class PlanDefinition:
    """One plan tier: billing terms, capability flags, daily ceilings, per-turn limits.

    Money is in the plan currency (the ``*_brl`` names follow :class:`~cogno_meter.types.Bill`).
    """

    id: str
    label: str
    # ── billing ───────────────────────────────────────────────────────
    monthly_token_limit: int          # billable tokens included per period; 0 = no monthly quota
    price_brl: float                  # subscription base per period; 0 = free or negotiated
    # Charge per 1M billable tokens past the allowance. 0 = the plan stops at its allowance
    # (``cogno_meter.evaluate_budget``) and is never billed for overage. Keep it above the provider
    # cost of the models the plan runs on, or the excess is sold at a loss.
    overage_price: float
    # ── capabilities ──────────────────────────────────────────────────
    is_premium: bool
    max_identities: int               # 0 = no limit
    is_multi_persona: bool
    has_cron_jobs: bool
    has_cloud_audio: bool             # paid speech providers; self-hosted audio is not a capability
    has_custom_smtp: bool
    has_custom_models: bool           # the tenant's own provider keys and models
    has_human_handoff: bool
    has_proactive_chat: bool          # the agent may open a conversation
    has_groups: bool                  # the agent may be served in a group room
    # ── daily ceilings ────────────────────────────────────────────────
    # The plan's value is the FLOOR, resolved at every read by
    # :func:`~cogno_meter.guard.ceilings.effective_daily_caps`; nothing is copied to a tenant row, so
    # a new tenant is born with it and a plan change moves it at once. ``0`` = no ceiling.
    daily_budget_brl: float           # money per day, the whole tenant
    identity_daily_budget_brl: float  # money per day, one contact
    # Token ceilings are a SHARE of the monthly quota, so a negotiated quota moves them with it.
    # They are the ones that bind on self-hosted models, whose provider cost is zero.
    daily_token_cap_pct: float
    identity_daily_token_cap_pct: float
    # ``True`` = a tenant's or contact's own value may only LOWER the plan's; ``False`` = it wins.
    daily_caps_fixed: bool
    identity_daily_caps_fixed: bool
    # ── per-turn limits, handed to the executor as ``plan_limits`` ────
    max_fc_steps: int
    max_fc_tokens: int
    max_mcp_iterations: int
    max_self_corrections: int = 1     # attempts; a plan that omits it does not buy re-execution
    allow_escalation: bool = False
    # ── optional terms ────────────────────────────────────────────────
    max_agent_documents: int = 0      # 0 = the deployment's own limit
    identity_daily_token_floor: int = 0     # no contact's daily token share is cut below this
    own_key_overage_factor: float = 1.0     # price factor for overage run on the tenant's own key

    def __post_init__(self) -> None:
        for name in _COUNTS:
            if not isinstance(getattr(self, name), int) or read_count(getattr(self, name), name) is None:
                raise UnreadableValue(name)
        for name in _AMOUNTS + _SHARES:
            if read_amount(getattr(self, name), name) is None:
                raise UnreadableValue(name)
        for name in _SHARES:
            if getattr(self, name) > 1:
                raise ValueError(f"{name} is a share: it cannot pass 1")
        for name in _FLAGS:
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be True or False")
        if self.monthly_token_limit == 0 and (self.daily_token_cap_pct
                                              or self.identity_daily_token_cap_pct):
            raise ValueError("a daily token share needs a monthly quota")

    def daily_token_cap(self, monthly_token_limit: Optional[int] = None) -> Optional[int]:
        """The tenant's token ceiling for one day, ``None`` when the plan sets none.

        ``monthly_token_limit`` is the quota the contract states; absent or ``0``, the plan's."""
        return token_cap(self.daily_token_cap_pct, monthly_token_limit or self.monthly_token_limit)

    def identity_daily_token_cap(self, monthly_token_limit: Optional[int] = None) -> Optional[int]:
        """One contact's token ceiling for one day, never below ``identity_daily_token_floor``."""
        return token_cap(self.identity_daily_token_cap_pct,
                         monthly_token_limit or self.monthly_token_limit,
                         floor=self.identity_daily_token_floor)

    def as_meter_plan(self) -> Plan:
        """The billing view: what :func:`cogno_meter.meter` and the invoice consume."""
        return Plan(name=self.label, monthly_token_limit=self.monthly_token_limit,
                    overage_price=self.overage_price, base_price=self.price_brl)

    def to_public_dict(self) -> dict:
        """The plan as a pricing page or a dashboard reads it: the ONE serialization of a plan."""
        return {
            "id": self.id,
            "label": self.label,
            "price_brl": self.price_brl,
            "monthly_token_limit": self.monthly_token_limit,
            "overage_price": self.overage_price,
            "overage_tenant_factor": self.own_key_overage_factor,
            "max_identities": self.max_identities,
            "is_premium": self.is_premium,
            "daily_caps": {
                "tenant_brl": self.daily_budget_brl,              # 0.0 = no ceiling
                "identity_brl": self.identity_daily_budget_brl,   # 0.0 = no ceiling
                "tenant_tokens": self.daily_token_cap(),          # None = no ceiling
                "identity_tokens": self.identity_daily_token_cap(),
                "tenant_fixed": self.daily_caps_fixed,
                "identity_fixed": self.identity_daily_caps_fixed,
            },
            "features": {
                "multi_persona": self.is_multi_persona,
                "cron_jobs": self.has_cron_jobs,
                "audio_cloud_voices": self.has_cloud_audio,
                "custom_smtp": self.has_custom_smtp,
                "custom_models": self.has_custom_models,
                "human_handoff": self.has_human_handoff,
                "proactive_chat": self.has_proactive_chat,
                "groups": self.has_groups,
                "escalation": self.allow_escalation,
            },
        }


def runtime_limits(plan: PlanDefinition) -> dict:
    """The per-turn limits of ``plan``, in the shape the executor reads from ``plan_limits``."""
    return {"max_fc_steps": plan.max_fc_steps, "max_fc_tokens": plan.max_fc_tokens,
            "max_self_corrections": plan.max_self_corrections,
            "max_mcp_iterations": plan.max_mcp_iterations,
            "allow_escalation": plan.allow_escalation, "plan_id": plan.id}


def _plan_key(plan_id: Any) -> str:
    return plan_id.strip().lower() if isinstance(plan_id, str) else ""


class PlanCatalogue:
    """The plans of a deployment, by id, with the plan an unknown id falls back to.

    ``fallback_id`` is required and must exist: a tenant with no live subscription, and a row whose
    plan id nobody declared, are held to it. Name the most restricted plan."""

    def __init__(self, plans: Mapping[str, PlanDefinition], *, fallback_id: str) -> None:
        self._plans: "dict[str, PlanDefinition]" = {}
        for key, plan in plans.items():
            if not _plan_key(key) or _plan_key(key) != _plan_key(plan.id) or _plan_key(key) in self._plans:
                raise ValueError("every plan is declared once, under its own id")
            self._plans[_plan_key(key)] = plan
        if _plan_key(fallback_id) not in self._plans:
            raise ValueError("fallback_id is not a plan of this catalogue")
        self.fallback = self._plans[_plan_key(fallback_id)]

    def get(self, plan_id: Optional[str]) -> PlanDefinition:
        """The plan called ``plan_id`` (case and blanks ignored), else the fallback."""
        return self._plans.get(_plan_key(plan_id), self.fallback)

    @property
    def premium_ids(self) -> "frozenset[str]":
        """The ids of the premium plans, for :func:`is_premium_subscription`."""
        return frozenset(key for key, plan in self._plans.items() if plan.is_premium)


def is_premium_subscription(sub: Any, *, premium_plan_ids: "frozenset[str]",
                            statuses: "frozenset[str]" = frozenset({"active"})) -> bool:
    """Whether ``sub`` is entitled to the premium capabilities: the ONE predicate for every gate.

    Both sides of the comparison ignore case and blanks, and a subscription that names no plan is
    never premium. ``statuses`` widens who counts as entitled: a gate asks for ``active``; an
    IRREVERSIBLE write that strips capabilities should also accept a status the provider sets while
    it is still retrying the payment."""
    allowed = named_set(statuses, "statuses")
    premium = {_plan_key(i) for i in named_set(premium_plan_ids, "premium_plan_ids")} - {""}
    if sub is None or getattr(sub, "status", "") not in allowed:
        return False
    return _plan_key(getattr(sub, "plan_id", "")) in premium


__all__ = ["PlanCatalogue", "PlanDefinition", "is_premium_subscription", "runtime_limits", "token_cap"]
