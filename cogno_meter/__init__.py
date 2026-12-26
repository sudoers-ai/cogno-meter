"""
cogno-meter — usage metering + pricing/overage for the Cogno stack.

Cross-modality usage (LLM/embedding tokens + STT/TTS characters) is normalized to
**billable tokens** and billed against a plan: a monthly token allowance plus a
per-million **overage** at the plan's rate. Local models cost nothing to run but
still consume the allowance; audio is char-metered with a multiplier so it costs
more. The real upstream **provider cost** is computed alongside, as transparency
only (with BYOK the client pays the provider directly).

Around that arithmetic sit the three things a bill needs to be true: the customer's
**subscription** and what a payment provider's event does to it (`subscriptions`,
`billing_events`), the **exchange rate** of the day the usage happened (`fx`), and a
**payment-provider gateway** (`stripe_gateway`, imported by path).

What was used is kept by the **ledger** (`cogno_meter.ledger`, imported by path): one priced
row for each call, one total for each company and period, over stores the host provides.
The **guard** (`cogno_meter.guard`, imported by path) reads it to say whether a turn may run,
and charges the overage of a closed period once.

Zero dependencies in the base install. The arithmetic and the subscription rules do no
I/O; the two modules that reach the network (`fx`, `stripe_gateway`) import their client
lazily, behind an extra. The host owns every value — plans, prices, keys, price ids, the
fixed exchange rate — and the durable stores.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

try:
    __version__ = _dist_version("cogno-meter")
except PackageNotFoundError:  # source tree without an installed dist (e.g. vendored checkout)
    __version__ = "0.0.0"


from cogno_meter.types import Bill, Modality, Plan, UsageRecord
from cogno_meter.pricing import (
    DEFAULT_AUDIO_MULTIPLIER,
    DEFAULT_RATES,
    DEFAULT_USD_BRL_RATE,
    PriceBook,
)
from cogno_meter.billing import (
    compute_bill,
    meter,
    total_billable_tokens,
    total_provider_cost_usd,
)
from cogno_meter.billing_events import (
    EVENT_CHECKOUT_COMPLETED,
    EVENT_IGNORED,
    EVENT_INVOICE_PAID,
    EVENT_PAYMENT_FAILED,
    EVENT_SUBSCRIPTION_DELETED,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
    BillingGateway,
    BillingOutcome,
    apply_billing_event,
)
from cogno_meter.budget import (
    BLOCKING_STATUSES,
    WARN_THRESHOLD,
    BudgetInputs,
    BudgetReason,
    BudgetVerdict,
    evaluate_budget,
)
from cogno_meter.fx import (
    DailyFxRates,
    FxRateStore,
    InMemoryFxRateStore,
    fetch_ptax,
)
from cogno_meter.subscriptions import (
    InMemorySubscriptionStore,
    Subscription,
    SubscriptionStore,
    effective_status,
    live_plan_id,
    subscription_active,
    subscription_expired,
)

__all__ = [
    "Modality",
    "UsageRecord",
    "Plan",
    "Bill",
    "PriceBook",
    "DEFAULT_RATES",
    "DEFAULT_USD_BRL_RATE",
    "DEFAULT_AUDIO_MULTIPLIER",
    "meter",
    "compute_bill",
    "total_billable_tokens",
    "total_provider_cost_usd",
    "evaluate_budget",
    "BudgetInputs",
    "BudgetVerdict",
    "BudgetReason",
    "BLOCKING_STATUSES",
    "WARN_THRESHOLD",
    # subscriptions: the row, the port, and what "live" means
    "Subscription",
    "SubscriptionStore",
    "InMemorySubscriptionStore",
    "subscription_active",
    "subscription_expired",
    "live_plan_id",
    "effective_status",
    # what a payment provider's event does to one
    "BillingEvent",
    "BillingGateway",
    "BillingOutcome",
    "apply_billing_event",
    "EVENT_CHECKOUT_COMPLETED",
    "EVENT_INVOICE_PAID",
    "EVENT_PAYMENT_FAILED",
    "EVENT_SUBSCRIPTION_UPDATED",
    "EVENT_SUBSCRIPTION_DELETED",
    "EVENT_IGNORED",
    # the exchange rate of the day the usage happened
    "DailyFxRates",
    "FxRateStore",
    "InMemoryFxRateStore",
    "fetch_ptax",
]
