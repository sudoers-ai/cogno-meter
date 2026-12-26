"""An invented plan catalogue and in-memory stores for the ``cogno_meter.guard`` tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from cogno_meter.guard.plans import PlanCatalogue, PlanDefinition


def plan(plan_id: str = "seed", **changes: Any) -> PlanDefinition:
    values: "dict[str, Any]" = dict(
        id=plan_id, label=plan_id.title(), monthly_token_limit=600_000, price_brl=0.0,
        overage_price=0.0, is_premium=False, max_identities=7, is_multi_persona=False,
        has_cron_jobs=False, has_cloud_audio=False, has_custom_smtp=False, has_custom_models=False,
        has_human_handoff=False, has_proactive_chat=False, has_groups=False, daily_budget_brl=4.0,
        identity_daily_budget_brl=0.3, daily_token_cap_pct=0.25, identity_daily_token_cap_pct=0.04,
        daily_caps_fixed=True, identity_daily_caps_fixed=True, identity_daily_token_floor=90_000,
        max_fc_steps=6, max_fc_tokens=22_000, max_mcp_iterations=2)
    values.update(changes)
    return PlanDefinition(**values)


SEED = plan()
GROVE = plan("grove", monthly_token_limit=2_000_000, price_brl=45.0, overage_price=3.2,
             daily_budget_brl=12.0, identity_daily_budget_brl=0.8, identity_daily_token_cap_pct=0.06,
             daily_caps_fixed=False, has_custom_models=True, has_groups=True,
             own_key_overage_factor=0.4)
CANOPY = plan("canopy", monthly_token_limit=8_000_000, price_brl=380.0, overage_price=2.9,
              is_premium=True, daily_budget_brl=60.0, identity_daily_budget_brl=1.5,
              identity_daily_token_cap_pct=0.06, daily_caps_fixed=False,
              identity_daily_caps_fixed=False, allow_escalation=True)
SKY = plan("sky", monthly_token_limit=400_000_000, overage_price=1.1, is_premium=True,
           daily_budget_brl=0.0, identity_daily_budget_brl=0.0, daily_token_cap_pct=0.0,
           identity_daily_token_cap_pct=0.0, daily_caps_fixed=False, identity_daily_caps_fixed=False)
CATALOGUE = PlanCatalogue({p.id: p for p in (SEED, GROVE, CANOPY, SKY)}, fallback_id="seed")


class Store:
    """``get`` answers ``value``, or raises it when it is an exception. Remembers its calls."""

    def __init__(self, value: Any = None) -> None:
        self.value = value
        self.calls: "list[tuple]" = []

    async def get(self, *key: Any) -> Any:
        self.calls.append(key)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def answer(value: Any) -> Any:
    if isinstance(value, Exception):
        raise value
    return value


class Ledger:
    """Tenant and contact spend and tokens; an exception instance is raised instead."""

    def __init__(self, *, spend: Any = 0.0, contact_spend: Any = 0.0, tokens: Any = 0,
                 contact_tokens: Any = 0) -> None:
        self.spend, self.contact_spend = spend, contact_spend
        self.tokens, self.contact_tokens = tokens, contact_tokens
        self.calls: "list[tuple]" = []

    async def daily_spend_brl(self, *, tenant_id: str, identity_id: Any) -> Any:
        self.calls.append(("spend", tenant_id, identity_id))
        return answer(self.spend if identity_id is None else self.contact_spend)

    async def daily_tokens(self, *, tenant_id: str, identity_id: Any) -> Any:
        self.calls.append(("tokens", tenant_id, identity_id))
        return answer(self.tokens if identity_id is None else self.contact_tokens)


class Monthly:
    def __init__(self, used: Any = 0) -> None:
        self.used = used
        self.calls: "list[tuple]" = []

    async def total(self, tenant_id: str, period: str) -> Any:
        self.calls.append((tenant_id, period))
        return answer(self.used)


def tenant(**settings: Any) -> SimpleNamespace:
    return SimpleNamespace(settings=settings)


def contact(user_id: str = "ana", **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, extra=extra)


def subscription(plan_id: str = "grove", **changes: Any) -> SimpleNamespace:
    values: "dict[str, Any]" = dict(plan_id=plan_id, status="active", expired=False,
                                    monthly_token_limit=None, overage_price=None, customer="acct-9")
    values.update(changes)
    return SimpleNamespace(**values)
