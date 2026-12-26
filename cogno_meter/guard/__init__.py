"""``cogno_meter.guard``: what a tenant may spend, and what is charged when it spends more.

* :mod:`~cogno_meter.guard.ceilings`: the pre-turn gate over the daily ceilings, the monthly quota
  and the subscription.
* :mod:`~cogno_meter.guard.plans`: the shape of a plan and the catalogue lookup.
* :mod:`~cogno_meter.guard.overage`: one invoice item per closed period, at most once.
* :mod:`~cogno_meter.guard.group`: the group rooms that cost the most.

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
from cogno_meter.guard.group import top_group_spend
from cogno_meter.guard.overage import (
    ChargeRejected,
    ContractGone,
    InvoiceItemGateway,
    OriginLedgerUnavailable,
    OverageBiller,
    OverageCharge,
    OverageMeter,
    OverageOutcome,
    OverageStatus,
    OverageUnsettled,
    PeriodNotClosed,
    PeriodTerms,
    PeriodTermsUnavailable,
    discounted_overage_brl,
    estimate_overage_brl,
    overage_key,
    overage_origin_split,
    overage_split_tokens,
    reconcile_origin_overage,
    resolve_billing_terms,
)
from cogno_meter.guard.plans import (
    PlanCatalogue,
    PlanDefinition,
    is_premium_subscription,
    runtime_limits,
    token_cap,
)

__all__ = [
    "AUDIT_ACTIONS", "BudgetDecision", "BudgetGuard", "ChargeRejected", "ContractGone",
    "DAILY_BUDGET_KEY",
    "DEGRADABLE", "DEGRADED_ACTION", "DEGRADE_MULTIPLE_KEY", "DailyCap", "DailyCaps", "DegradeBound",
    "GuardPolicy", "InvoiceItemGateway", "MonthlyUsage", "ON_THE_HOUSE_ACTION", "OnFailure",
    "OriginLedgerUnavailable", "OverageBiller", "OverageCharge", "OverageMeter", "OverageOutcome",
    "OverageStatus", "OverageUnsettled", "PeriodNotClosed", "PeriodTerms", "PeriodTermsUnavailable",
    "PlanCatalogue", "PlanDefinition",
    "QuotaExceededError", "SpendLedger", "TokenCapReason", "UNVERIFIED_ACTION", "UnreadableValue",
    "UnverifiedReason", "default_text", "degrade_bound", "degrade_multiple",
    "discounted_overage_brl", "effective_daily_caps", "estimate_overage_brl",
    "is_premium_subscription", "overage_key", "overage_origin_split", "overage_split_tokens",
    "reconcile_origin_overage", "resolve_billing_terms", "runtime_limits", "token_cap",
    "top_group_spend",
]
