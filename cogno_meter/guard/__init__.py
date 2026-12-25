"""``cogno_meter.guard``: what a tenant may spend, and what is charged when it spends more.

* :mod:`~cogno_meter.guard.plans`: the shape of a plan and the catalogue lookup.

The stores, the plan values, the texts and the clock are the deployment's, handed in as arguments.
See ``docs/GUARD.md``.
"""

from cogno_meter.guard._numbers import UnreadableValue
from cogno_meter.guard.plans import (
    PlanCatalogue,
    PlanDefinition,
    is_premium_subscription,
    runtime_limits,
    token_cap,
)

__all__ = [
    "PlanCatalogue", "PlanDefinition", "UnreadableValue", "is_premium_subscription",
    "runtime_limits", "token_cap",
]
