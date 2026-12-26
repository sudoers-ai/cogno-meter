# cogno-meter

**Usage metering + pricing/overage for the [Cogno](https://github.com/sudoers-ai/cogno-anima) cognitive pipeline** — cross-modality billable-token accounting against a plan allowance.

`cogno-meter` turns raw usage (LLM/embedding **tokens** + STT/TTS **characters**) into a bill. It used to own that arithmetic alone; it now also owns what a bill needs around it:

- the **ledger** of what was used — one priced row for each call, one total for each company and period;
- the **guard** — whether a turn may run, and the excess of a closed period charged once;
- the **reports** — what a company and each person in it spent, told to whoever may know it;
- the customer's **subscription** — its shape, its store port, whether it is live, and what a payment provider's event does to it;
- the **exchange rate** of the day the usage happened;
- the **gateway** to the payment provider.

Zero dependencies in the base install: the two parts that reach the network import their client lazily, behind an extra. The host still owns every *value* — plans, price book, keys, price ids, the fixed exchange rate — and every durable store. The arithmetic was adapted clean-room from the parent Cogno SaaS's `pricing` / `metering` / `db_billing`.

> Status: **alpha** — the core, the modules around it and the unit suite are in place.

## The billing model

- **Everything counts as billable tokens.** A **local** model costs nothing to run, but its tokens still draw down the monthly allowance.
- **Audio is char-metered, with a multiplier.** STT/TTS usage is measured in characters and multiplied (default `2×`) so audio is more expensive per the allowance.
- **Overage is per-plan, not per-model.** Beyond the monthly allowance, the customer is charged the **plan's** rate per million tokens — cheap, because the platform runs local models. **BYOK is not exempt**: over the limit you pay the override even with your own API key.
- **Provider cost is transparency only.** The real upstream cost (per-model price book) is computed alongside so the client can track external-LLM spend; for external models under BYOK the client pays the provider directly. It is **not** the platform charge.

## Use

```python
from cogno_meter import meter, Plan, PriceBook, UsageRecord, Modality

plan = Plan(name="Básico", monthly_token_limit=500_000, overage_price=0.05, base_price=20.0)
book = PriceBook.default()                 # or PriceBook.from_mapping(host_pricing_dict)

records = [                                 # a period's usage (from synapse + vox)
    UsageRecord(Modality.LLM, "ollama:mistral:latest", tokens_in=1_000_000, tokens_out=200_000),
    UsageRecord(Modality.TTS, "local:kokoro", chars=50_000),     # 50k × 2 = 100k billable tokens
]

bill = meter(records, plan=plan, book=book)
# bill.total_tokens=1_300_000  overage_tokens=800_000  overage_cost=0.04
# bill.total=20.04  provider_cost_brl=0.0   (all local → free upstream)
```

External, paid model (transparency cost appears, charge stays plan-based):

```python
records = [UsageRecord(Modality.LLM, "openai:gpt-4.1-mini", tokens_in=1_000_000, tokens_out=500_000)]
bill = meter(records, plan=plan, book=book)
# overage_cost=0.05  total=20.05  (platform charge — plan rate)
# provider_cost_usd=1.20  provider_cost_brl=6.84  (transparency — client pays OpenAI via BYOK)
```

## The price book

`PriceBook` resolves a model's rate by exact match → fuzzy version-prefix → provider `_default` (self-hosted = 0), and converts USD→currency. The lib ships an **illustrative** seed (`DEFAULT_RATES`); a host injects its own via `PriceBook.from_mapping(...)` (load your YAML/JSON/DB and pass a plain mapping — no YAML dependency here). Units: LLM/embedding USD per 1M tokens, STT USD per minute, TTS USD per 1M characters.

## Subscriptions, and what a payment event does to one

A `Plan` is a catalog entry; a `Subscription` is one customer's instance of it — status, period, the
provider's ids. The library owns the row's shape, the `SubscriptionStore` port (with an in-memory
adapter) and **one definition of "live"**, because the `status` column alone does not answer it: only
a provider event changes that column, so a period that simply ran out stays `active` forever.

```python
from cogno_meter import (BillingEvent, EVENT_CHECKOUT_COMPLETED, InMemorySubscriptionStore,
                         apply_billing_event, effective_status, live_plan_id)

plans = {"team": Plan(name="Team", monthly_token_limit=2_000_000, overage_price=1.0, base_price=50.0),
         "starter": Plan(name="Starter", monthly_token_limit=50_000, overage_price=0.0)}
store = InMemorySubscriptionStore()                  # yours is durable; the port has three methods

event = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="team")
await apply_billing_event(event, subscriptions=store, plans=plans, default_plan_id="starter")

sub = await store.get("acme")
live_plan_id(sub, default_plan_id="starter")         # "team" while it is live, "starter" after
effective_status(sub)                                # what to SHOW: "expired" once the period ended
```

`default_plan_id` is the plan of a customer who has none. It is required and has no default: only
your catalog knows its name. A `BillingGateway` adapter turns a provider's webhook into the
`BillingEvent`; `apply_billing_event` knows no provider, so the state logic is testable without one.

Webhooks arrive late, twice and out of order, so none is taken at its word. A paid or a failed invoice and
an update are only the news that something changed: the engine asks the adapter what the subscription is
**now** (`gateway=`, `read_subscription`) and writes that, or writes nothing and says `NOT_READ_BACK`. An
event about another subscription changes nothing, and only a new checkout brings a canceled customer back.
The answer is a `BillingOutcome`, true for an event applied whole and for nothing else. A plan nobody can
name never replaces the one the customer has: a change to one is an `UNKNOWN_PLAN`, and a purchase of one
is an `UNKNOWN_PURCHASE`, written nowhere. Answer all three with an error, and tell a person about the
last two. An invoice paid for a subscription that is over is a `PAID_BUT_ENDED`: tell a person too. Persist
the row's `bought_at`, `terms_at` and `state_at`, and apply one event at a time for each customer; both are
explained in [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md).

## The payment gateway

`StripeBillingGateway` is that adapter for Stripe — checkout, customer portal, webhook, and the
one-off invoice item that collects an overage `Bill`:

```python
from cogno_meter.stripe_gateway import StripeBillingGateway     # pip install "cogno-meter[stripe]"

gateway = StripeBillingGateway(
    api_key=read_key,                        # a string, or a function asked before every call
    webhook_secret=webhook_secret,
    price_map={"team": team_price_id},       # {plan id: Stripe price id}
    unknown_price_plan_id="starter",         # for a customer with no plan, at a price not in price_map
    billing_page="https://app.example.com/billing",
)
url = await gateway.create_checkout("acme", "team")
event = await gateway.verify_and_parse(body, signature)         # → apply_billing_event(…, gateway=gateway)
```

Every setting is required: the library reads no environment variable and ships no key, price, plan or
address. A plan is given by a checkout that sold a subscription, once nothing is owed on it — paid at
once, paid days later by bank slip, or free for a trial — and while the subscription is live. From there
on the status, the plan and the period are the ones the provider answers when it is asked. The keywords
that undo any of that are marked **UNSAFE** where they are documented.

A failed call raises `PaymentProviderError` carrying the SDK's error **class and code** and never its
text, which can hold a customer's data; `IdempotencyError` is the one refusal that must not be retried.
Two-decimal currencies only: any other raises instead of charging a hundred times over. The limits of
what it reads from a webhook are in [`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md).

## The exchange rate of the day

Provider cost is in USD and shown in BRL. Converting when somebody *reads* the figure restates
history every time the rate moves, so `DailyFxRates` resolves **one rate per UTC day** for you to
stamp on the usage row when you *write* it:

```python
from cogno_meter import DailyFxRates

fx = DailyFxRates(fallback=5.0, store=my_rate_store)   # pip install "cogno-meter[fx]"
rate = await fx.today()                                # stamp it on the row; reads multiply
rate, source = await fx.probe()                        # at start-up: is this a real quote?
```

It asks, in order: the process cache, your `FxRateStore`, the Brazilian central bank's official
closing rate (PTAX, free and keyless, walking back over weekends and holidays), the last rate ever
stored, and finally `fallback`. No step raises, a value that is not a rate (zero, negative, NaN,
infinite) is refused, and an estimate is still called one however many times it is read. `fallback` is
required — the library does not guess an exchange rate — and `enabled=False` pins it, with no lookups
at all.

## The ledger

`cogno_meter.ledger` keeps what was used, and the arithmetic above reads it: one priced row for each call,
and one total for each company and period.

```python
import asyncio
from types import SimpleNamespace as Call

from cogno_meter import Plan, PriceBook
from cogno_meter.ledger import InMemoryUsageEventStore, InMemoryUsageStore, LedgerRules, Meter


async def main():
    rules = LedgerRules(unstamped_rate=5.0)          # converts a row that carries no rate of its own
    rows = InMemoryUsageEventStore(rules)
    meter = Meter(InMemoryUsageStore(), events=rows, rules=rules, book=PriceBook.default(),
                  embedding_model="local:embedding", fallback_rate=5.0)
    turn = Call(stage_metrics=[Call(stage="answer", model="openai:gpt-4.1-mini", tokens_in=1_000_000,
                                    tokens_out=500_000, embedding_tokens=0)])
    for _delivery in range(2):                       # the same usage, reported twice, is counted once
        await meter.record_turn("bakery-one", turn, usage_id="run-1", identity_id="rosa")

    bill = await meter.bill("bakery-one", Plan("small", 1_000_000, overage_price=0.05, base_price=20.0))
    print(bill.total_tokens, bill.overage_tokens, round(bill.total, 3))        # 1500000 500000 20.025
    for used in await meter.usage_by_stage("bakery-one"):
        print(used.stage, used.total_tokens, round(used.provider_cost_brl, 2))  # answer 1500000 6.0


asyncio.run(main())
```

- **One company for each write.** `record_events(rows, tenant_id=...)` refuses them all when one belongs to
  somebody else.
- **An amount is an amount.** NaN, infinity, a negative, a boolean or an absurd number raises
  `LedgerRefused`, and nothing is written.
- **Usage is counted once.** Every row has a `usage_id`, and an id already held is not added again.
- **A write that failed says so.** `LedgerWriteError` carries which totals had already advanced and the rows
  that were not written. A daily ceiling that asks the meter gets `None` for the next five minutes, then what
  those rows cost, and never zero. Another process does not know of them: see the guide.
- **Nothing is free by accident.** A modality nobody priced is refused; list the free ones by name.

What to give it, and what it asks of a durable store, is in
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md).

## The guard: ceilings, quota and overage

`cogno_meter.guard` decides whether a turn may run, and charges the excess of a closed period once. It
awaits the stores and the payment gateway you inject, opens no connection of its own, and brings no plan,
price or text of yours.

```python
import asyncio
from types import SimpleNamespace

from cogno_meter.guard import (BudgetGuard, GuardPolicy, OnFailure, PlanCatalogue, PlanDefinition,
                               QuotaExceededError)

starter = PlanDefinition(
    id="starter", label="Starter", monthly_token_limit=600_000, price_brl=0.0, overage_price=0.0,
    is_premium=False, max_identities=50, is_multi_persona=False, has_cron_jobs=False,
    has_cloud_audio=False, has_custom_smtp=False, has_custom_models=False, has_human_handoff=True,
    has_proactive_chat=False, has_groups=False,
    daily_budget_brl=4.0, identity_daily_budget_brl=0.3,
    daily_token_cap_pct=0.25, identity_daily_token_cap_pct=0.15,
    daily_caps_fixed=True, identity_daily_caps_fixed=True,
    max_fc_steps=4, max_fc_tokens=8_000, max_mcp_iterations=4)


class Tenants:
    async def get(self, tenant_id):
        return SimpleNamespace(settings={})


class Contacts:
    async def get(self, tenant_id, user_id):
        return None                                                      # no ceiling of their own


class Ledger:                                                            # yours: a cogno_meter.ledger.Meter
    spent = 1.0

    async def daily_spend_brl(self, *, tenant_id, identity_id):
        return self.spent

    async def daily_tokens(self, *, tenant_id, identity_id):
        return 1_000


class Monthly:                                                           # and its UsageStore
    async def total(self, tenant_id, period):
        return 20_000


async def main():
    ledger = Ledger()
    guard = BudgetGuard(
        tenants=Tenants(), identities=Contacts(), events=ledger, usage=Monthly(),
        catalogue=PlanCatalogue({"starter": starter}, fallback_id="starter"),
        policy=GuardPolicy(on_ledger_failure=OnFailure.REFUSE),
        plan_id_of=lambda sub: "starter", is_expired=lambda sub: False,
        period=lambda: "2031-04")
    print((await guard.authorize_turn("acme")).plan_limits["plan_id"])   # starter
    ledger.spent = 4.0
    try:
        await guard.authorize_turn("acme")
    except QuotaExceededError as refusal:
        print(refusal.reason.value)                                      # tenant_daily_budget


asyncio.run(main())
```

The whole contract, with the table of options and the rules of an overage charge, is in
[`docs/GUARD.md`](docs/GUARD.md).

## The reports

`cogno_meter.reports` answers what one company spent, and what each person in it did, to a role that may
see it. A read that failed is said as such, and never as zero.

```python
import asyncio
import time

from cogno_meter.ledger import InMemoryUsageEventStore, LedgerRules, UsageEvent
from cogno_meter.reports import CostReports, reach_of_roles

rules = LedgerRules(unstamped_rate=5.0)
ledger = InMemoryUsageEventStore(rules)
reports = CostReports(ledger, rules=rules, tz_name="America/Sao_Paulo",
                      reach_of=reach_of_roles(everyone={"owner"}, own={"clerk"}))


async def main():
    now = time.time()
    await ledger.record_many([UsageEvent(
        tenant_id="bakery-one", period=time.strftime("%Y-%m", time.gmtime(now)), stage="answer",
        model="small", modality="llm", tokens_in=900, tokens_out=100, total_tokens=1000,
        provider_cost_usd=0.02, identity_id="rosa", created_at=now - 1, persona_id="coach")])
    answer = await reports.figures(tenant_id="bakery-one", role="owner", granularity="persona")
    print(answer.text.splitlines()[-1])                      # - coach: 1,000 tokens | R$ 0.1000
    print(answer.data["total"]["tokens"])                    # 1000
    for role, named in (("guest", None), ("clerk", "ivo"), ("owner", "")):
        answer = await reports.figures(tenant_id="bakery-one", role=role, caller_id="rosa", user_id=named)
        assert answer.status == "refused" and answer.data is None


asyncio.run(main())
```

The options that loosen it, the cost tool of a language model and the audit trail are in
[`docs/REPORTS.md`](docs/REPORTS.md).

## Boundary

| Concern | Owner |
| --- | --- |
| Price book resolution, per-modality cost, audio char×multiplier, overage math | **cogno-meter** |
| Plan/allowance/overage-price values, price book values | **host** |
| The subscription's shape and port, whether it is live, what a billing event does to it | **cogno-meter** |
| Which USD→BRL rate a day has | **cogno-meter** |
| Talking to the payment provider: checkout, portal, webhook signature, invoice item | **cogno-meter** |
| The provider's keys, price ids, and which plan each one is | **host** |
| The fixed fallback rate, stamping the rate on each row | **host** |
| Usage rows, period totals, who is charged for a call, the reads by day, person or model | **cogno-meter** (`ledger`) |
| Whether a turn may run, and the overage of a closed period | **cogno-meter** (`guard`) |
| Cost reports in text and figures, who may see whose, the reading of an audit trail | **cogno-meter** (`reports`) |
| The role names, the directories, the description of the tool a model reads | **host** |
| Durable stores (the ledger's tables, the subscription rows, the daily rates), when a period is billed | **host** |
| The webhook endpoint, who may open a checkout for whom | **host** |
| Per-tenant model overrides, BYOK key storage | **host** |

`meter` consumes usage produced by `cogno-synapse` (tokens) and `cogno-vox` (audio chars); it never imports them — usage is handed in as plain `UsageRecord`s.

## The Cogno ecosystem

`cogno-meter` is one organ of **[Cogno](https://github.com/sudoers-ai)** — a family of
small, composable, Apache-2.0 libraries that together form a complete
conversational-agent platform. Each library owns a single concern and stays
infra-agnostic; a **host** assembles them into a running agent:

![The Cogno ecosystem](docs/assets/cogno-ecosystem.svg)

The open-source libraries are the organs; the **host is the body** that joins
them. Our reference host — `cogno-host`, with its `cogno-ui` dashboard — is the
private product layer, but it holds no special powers: everything it does rides
on the public seams documented in each library's `docs/HOST_INTEGRATION.md`, so
you can assemble a body of your own.

## Test

```bash
pip install -e ".[dev]"
pytest tests/unit -q
```
