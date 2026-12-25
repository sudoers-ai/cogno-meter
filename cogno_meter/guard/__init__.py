"""``cogno_meter.guard``: what a tenant may spend, and what is charged when it spends more.

* :mod:`~cogno_meter.guard.ceilings`: the pre-turn gate over the daily ceilings, the monthly quota
  and the subscription.
* :mod:`~cogno_meter.guard.plans`: the shape of a plan and the catalogue lookup.

The stores, the plan values, the texts and the clock are the deployment's, handed in as arguments.
See ``docs/GUARD.md``.
"""

from cogno_meter.guard._numbers import UnreadableValue
from cogno_meter.guard.ceilings import (
    AUDIT_ACTIONS,
    DAILY_BUDGET_KEY,
    DEGRADABLE,
    DEGRADE_MULTIPLE_KEY,
    DEGRADED_ACTION,
    ON_THE_HOUSE_ACTION,
    UNVERIFIED_ACTION,
    BudgetDecision,
    BudgetGuard,
    DailyCap,
    DailyCaps,
    DegradeBound,
    GuardPolicy,
    MonthlyUsage,
    OnFailure,
    QuotaExceededError,
    SpendLedger,
    TokenCapReason,
    UnverifiedReason,
    default_text,
    degrade_bound,
    degrade_multiple,
    effective_daily_caps,
)
from cogno_meter.guard.plans import (
    PlanCatalogue,
    PlanDefinition,
    is_premium_subscription,
    runtime_limits,
    token_cap,
)

__all__ = [
    "AUDIT_ACTIONS", "BudgetDecision", "BudgetGuard", "DAILY_BUDGET_KEY", "DEGRADABLE",
    "DEGRADED_ACTION", "DEGRADE_MULTIPLE_KEY", "DailyCap", "DailyCaps", "DegradeBound",
    "GuardPolicy", "MonthlyUsage", "ON_THE_HOUSE_ACTION", "OnFailure", "PlanCatalogue",
    "PlanDefinition", "QuotaExceededError", "SpendLedger", "TokenCapReason", "UNVERIFIED_ACTION",
    "UnreadableValue", "UnverifiedReason", "default_text", "degrade_bound", "degrade_multiple",
    "effective_daily_caps", "is_premium_subscription", "runtime_limits", "token_cap",
]
