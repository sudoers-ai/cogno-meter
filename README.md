# cogno-meter

**Usage metering + pricing/overage for the [Cogno](https://github.com/sudoers-ai/cogno-anima) cognitive pipeline** — cross-modality billable-token accounting against a plan allowance.

`cogno-meter` turns raw usage (LLM/embedding **tokens** + STT/TTS **characters**) into a bill, and keeps the state that bill hangs on: the customer's subscription, and what a payment provider's event does to it, and the exchange rate of the day the usage happened. Zero dependencies in the base install; what reaches the network sits behind an extra — the host owns the plan values, the price book values and the durable stores. Adapted clean-room from the parent Cogno SaaS's `pricing` / `metering` / `db_billing`.

> Status: **alpha** — the pricing + overage core and the unit suite are in place.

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

Webhooks arrive late, twice and out of order, so every event is compared with the row first: one about
another subscription changes nothing, one older than what the row knows does not overwrite it, and only
a new checkout brings a canceled customer back. The answer is a `BillingOutcome`, true for an event
applied whole and for nothing else. A plan nobody can name never replaces the one the customer has: a
change to one is an `UNKNOWN_PLAN`, and a purchase of one is an `UNKNOWN_PURCHASE`, written nowhere.
Answer both with an error, and tell a person. Persist the row's `bought_at`, `terms_at` and
`state_at`, and apply one event at a time for each customer; both are explained in
[`docs/HOST_INTEGRATION.md`](docs/HOST_INTEGRATION.md).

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

## Boundary

| Concern | Owner |
| --- | --- |
| Price book resolution, per-modality cost, audio char×multiplier, overage math | **cogno-meter** |
| Plan/allowance/overage-price values, price book values | **host** |
| The subscription's shape and port, whether it is live, what a billing event does to it | **cogno-meter** |
| Which USD→BRL rate a day has | **cogno-meter** |
| The fixed fallback rate, stamping the rate on each row | **host** |
| Durable stores (the token ledger, the subscription rows, the daily rates), invoicing | **host** |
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
