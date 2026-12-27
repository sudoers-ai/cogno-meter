# Host Integration Guide

How to wire `cogno-meter` into a real application. The library ships the
**pricing + overage math**, the **subscription rules**, the **daily exchange rate**, a
**payment-provider gateway**, the **ledger** of what was used, the **guard** that spends by it and the **reports** that tell it; the host owns the **values and the persistence**. This is the human-facing companion to `examples/host_min.py`.

> TL;DR — feed `meter(...)` a period's `UsageRecord`s (tokens from cogno-synapse,
> chars from cogno-vox), a `Plan`, and a `PriceBook`. It returns a `Bill`: what to
> charge (plan allowance + per-million overage) plus the provider cost for
> transparency.

---

## 1. The boundary

| Concern | Owner |
| --- | --- |
| Price book resolution, per-modality cost, USD→currency, audio char×multiplier, overage math | **meter** |
| Plan/allowance/overage-price **values**; price book **values** | **host** |
| `Subscription` (shape, port, "is it live?"), `apply_billing_event` | **meter** |
| `DailyFxRates`: the USD→BRL rate of a UTC day | **meter** |
| `StripeBillingGateway`: checkout, portal, webhook signature, invoice item | **meter** |
| The provider's keys and price ids; the webhook endpoint; who may act for which tenant | **host** |
| `cogno_meter.ledger`: usage rows, period totals, who is charged for a call, the reads by day, person or model | **meter** |
| `cogno_meter.guard`: whether a turn may run, and the overage of a closed period | **meter** |
| `cogno_meter.reports`: cost reports, and the reading of an audit trail | **meter** |
| Role names, directories, the description of the cost tool a model reads | **host** |
| Durable stores: the ledger's tables, the subscription rows, the daily rates; billing period boundaries | **host** |
| Per-tenant model overrides, BYOK key storage, when a period is billed | **host** |

`meter(...)` is pure (no I/O) and consumes plain `UsageRecord`s — it never imports
`cogno-synapse` or `cogno-vox`. The ledger writes through the stores you give it.

---

## 2. Build the inputs

**Price book** — the lib ships an illustrative `DEFAULT_RATES` seed; inject your
own (prices drift; keep them host-side):

```python
import yaml
from cogno_meter import PriceBook

book = PriceBook.from_mapping(yaml.safe_load(open("pricing.yaml")))
# mapping keys: llm/embedding/stt/tts + usd_brl_rate + audio_multiplier
```

Resolution is exact → fuzzy version-prefix → provider `_default` (self-hosted = 0).
Units: LLM/embedding USD per 1M tokens, STT USD per minute, TTS USD per 1M chars.

**Plan** — host-owned values:

```python
from cogno_meter import Plan
plan = Plan(name="Premium", monthly_token_limit=5_000_000, overage_price=0.04, base_price=99.0)
```

**Usage** — translate your producers into `UsageRecord`s:

```python
from cogno_meter import UsageRecord, Modality

# from a cogno-synapse / cogno-anima StageMetrics:
UsageRecord(Modality.LLM, sm.model, tokens_in=sm.tokens_in, tokens_out=sm.tokens_out)
# from a cogno-vox result (audio is char-metered):
UsageRecord(Modality.STT, "local:faster-whisper", chars=transcription.chars)
UsageRecord(Modality.TTS, "local:kokoro", chars=synthesis.chars)
```

---

## 3. Compute the bill

```python
from cogno_meter import meter
bill = meter(period_records, plan=plan, book=book)
```

`Bill` fields:

- `total_tokens` — billable tokens for the period (audio already `chars × multiplier`).
- `overage_tokens` / `overage_cost` — tokens beyond the allowance, charged at the
  **plan's** per-million rate (the platform charge).
- `total` — `base_price + overage_cost` (what the customer pays).
- `provider_cost_usd` / `provider_cost_brl` — the real upstream cost, **transparency
  only** (with BYOK the client pays the provider directly; this is not the charge).

**A damaged number is refused.** NaN, an infinity, a negative, a boolean and text raise `ValueError`,
with the name of the field and not its value, wherever they would decide a limit or a charge: the
counts of a record, the plan's terms, the numbers of a `PriceBook` (when it is built), every field of
`BudgetInputs`, the amount of an invoice item. A `Decimal` is accepted.

* Convert text yourself, where you know what it should be.
* "No limit" is `None` or `0`. A negative budget is not one.
* A measurement you do not have is `None`, never `0`. `evaluate_budget` accepts it only where no
  ceiling is set: with one set it raises, because it cannot say whether the turn fits. Refuse the turn
  there, or let it run as a decision of your own.
* In a `UsageRecord`, a token or character count of `None` is a field that is not of that modality, and
  adds nothing to the billable tokens.

---

## 4. The model in one paragraph

Everything counts as billable tokens. A **local** model costs nothing to run but
still draws down the monthly allowance. Audio is **char-metered** and multiplied
(default `2×`) so it costs more. Beyond the allowance, the customer pays the
**plan's** override per million tokens — cheap, because the platform runs local
models — and **BYOK is not exempt** (over the limit you pay the override even with
your own key). The provider price book yields a separate number used only so the
client can see external-LLM spend.

---

## 5. Accumulation across a period

`meter` is stateless: you decide what "the period" is. `cogno_meter.ledger` (section 10) keeps the usage for
you, over your tables. To keep it yourself, there are two common shapes:

1. **Recompute** — persist each turn's `UsageRecord`s and call
   `meter(all_records_this_month, ...)` for the current bill.
2. **Running totals** — keep the period's `total_billable_tokens` and
   `provider_cost_usd` accumulators (use `total_billable_tokens(...)` /
   `total_provider_cost_usd(...)` per turn) and call `compute_bill(...)` at billing
   time.

Either way the tables and the period boundaries are the host's.

---

## 6. Subscriptions and billing events

Implement `SubscriptionStore` over your database — `get(tenant_id)`, `put(sub)` and
`get_by_customer(customer_id)`, one row per tenant. The third exists because most of a provider's
events name only its own customer; it must answer `None` for a blank id, which every customer who
never paid shares.

Ask the row through the functions, never through its columns:

| Question | Ask | Not |
| --- | --- | --- |
| Is the customer on their plan? | `subscription_active(sub)` | `sub.status == "active"` |
| Which plan's limits apply? | `live_plan_id(sub, default_plan_id=...)` | `sub.plan_id` |
| What does the screen say? | `effective_status(sub)` | `sub.status` |
| Why was a turn refused — inactive or expired? | `subscription_expired(sub)`, which is also what `BudgetInputs.subscription_expired` wants | comparing the date yourself |

A blank `expires_at` means "no end date", a malformed one never locks a paying customer out, and each
function takes `now=` when you own the clock.

`apply_billing_event(event, subscriptions=, plans=, default_plan_id=, gateway=)` takes all of them on every
call and returns a `BillingOutcome`. It is true in a condition (and `outcome.ok`) for `APPLIED` alone;
`outcome.written` says whether the row changed. Decide what to do on the outcome, never on what the log
says: the log is for a person.

| Outcome | Row written? | What happened | What to do |
| --- | --- | --- | --- |
| `APPLIED` | yes | the event is on the row | after a checkout, compare the row's `stripe_subscription_id` with the one it had: the outcome is the same when it took another's place (*One subscription for each customer*, below) |
| `UNKNOWN_PLAN` | yes, all but the plan | nobody can name what was paid for: your catalog lacks the plan, or the gateway's `price_map` lacks the price or could not read it. The customer keeps the plan and the limits they had; one with no plan but the default gets `unknown_price_plan_id` | **tell a person, and answer with an error.** The next delivery is applied whole if the price can be read by then, or has been mapped |
| `UNKNOWN_PURCHASE` | no | the same, for a purchase by a customer who has a plan. It did not pay for that plan, so the row stays as it was and the subscription on it is still followed | **tell a person, and answer with an error.** Somebody paid and has nothing for it yet: map the price, or end that subscription at the provider |
| `NOT_READ_BACK` | no | the provider could not be asked what the subscription is now, its answer was not usable, or the call had no `gateway` | **answer with an error**: the next delivery asks again. Watch `billing_event_not_read_back`; see *Order*, below |
| `UNKNOWN_CUSTOMER` | no | nobody on record matches | answer with an error; see below |
| `OTHER_SUBSCRIPTION` | no | the event is about another subscription, or does not say which; or the row has no subscription because it is a courtesy, or `inactive` | nothing, unless it is an `invoice_paid` that names a subscription: then **tell a person**. Somebody paid for a subscription that no row follows, and has nothing for it here. It is no news when that subscription's own checkout is applied a moment later |
| `OLDER_EVENT` | no | something newer is already on the row | nothing |
| `SUBSCRIPTION_ENDED` | no | the stored subscription is canceled, and only a new checkout brings a customer back | nothing |
| `PAID_BUT_ENDED` | no | an invoice of that canceled subscription was paid: the provider allows it for one left open | **tell a person.** Somebody paid and has nothing for it: refund the invoice, or sell them a new subscription. It is no news when the invoice was paid before the end and only arrived after it |
| `IGNORED` | no | not an event a subscription reacts to | nothing |

Answer the webhook with 200 for the outcomes that say *nothing*, and for `APPLIED`; also when an
`OTHER_SUBSCRIPTION` is one to tell a person about, and for `PAID_BUT_ENDED`: told again, the event ends
the same way. An error makes the provider send the event again,
for a few days, and there it helps: an invoice can arrive **before** the checkout that creates its row,
and the redelivery finds it. When a paid invoice is still an `UNKNOWN_CUSTOMER` a day later, somebody is
paying and has no plan: tell a person.

**Order.** The order of webhooks is NOT trusted, and neither is what they say. They arrive late, twice
and in any order, and even one on time says only a part: an old bill paid today says nothing of the year the
customer bought yesterday. So an invoice, paid or failed, and an update are only the news that something
changed. The engine asks the provider what the subscription is NOW, and writes the answer.

* You MUST pass `gateway=`, the same object that parsed the webhook. Without it none of those events is
  ever applied: each is a `NOT_READ_BACK`, and customers who pay run out at the end of the period.
* You MUST answer `NOT_READ_BACK` with an error. The row is as it was: on the event's word alone a
  customer who paid could be cut, and one who owes could be served. The provider sends it again, for a
  few days, and after that it is gone: see *After an outage*, below.

If you write your own `BillingGateway`, its `read_subscription(subscription_id)` MUST:

* ask the provider in that call. No cache, no copy of a webhook, and no replica that lags behind;
* return a `BillingEvent` of type `subscription_updated` with that same `stripe_subscription_id` and the
  subscription's own state: `status` (`active`, `past_due` or `canceled`; never `active` for one whose
  latest bill was refused), `plan_id`, `expires_at` (the end of the period it is in), and
  `cancel_at_period_end`;
* put in `read_at` the time it ASKED, taken before the call, with its offset;
* say `price_known=False` when it cannot name the plan. The plan the customer has then stays;
* raise when the provider does not answer, and say so within ten seconds, retries included: the lock
  below is held meanwhile. Never guess, and never answer from memory.

An answer of another type, about another subscription, with another status, with no `read_at`, or older
than the row is not used: it is a `NOT_READ_BACK` too. An update that already has a `read_at` was read
back by the adapter, and is not asked for again.

A checkout and the end of a subscription are not read back here: `StripeBillingGateway` reads what a
checkout sold, and an end is final. Persist these three columns with the rest of the row, as text; they
put in order what was read:

| Column | Holds the time of | Without it |
| --- | --- | --- |
| `bought_at` | the newest checkout whose plan could be named | an older checkout, delivered late, replaces a newer purchase |
| `terms_at` | the newest facts that said which plan this is | a checkout told again brings an earlier plan back |
| `state_at` | the newest facts of any kind | a checkout told again, or an answer that was not fresh, undoes what was read since |

A store that drops them still tells subscriptions apart and still keeps a canceled one canceled.

Two more columns are how an event finds its row, and it takes BOTH: `stripe_customer_id`, because after the
checkout an event names only the provider's customer, and `stripe_subscription_id`, which says whether it is
about the subscription you follow. On a row that has only the second, every invoice and every update is an
`UNKNOWN_CUSTOMER`.

* A row you write yourself — a grant, a correction — should carry `terms_at` and `state_at`, or
  something from before it will overwrite it. Never a time that has not come: until it does, every
  answer is older than the row.
* You MUST NOT write a courtesy over a subscription that is still live at the provider. The row keeps that
  subscription's id, so its next event puts the subscription's plan and date over the courtesy's, and the
  courtesy outlives the day it should end. The library does not see that write, so your application has to
  refuse it. Under the customer's lock, read the row and ask exactly this; the date does not matter, because
  a subscription whose payment is late is still live:

  ```python
  def courtesy_refused(row):
      return row is not None and bool(row.stripe_subscription_id) and row.status != "canceled"
  ```

  End the subscription at the provider first, wait until the row says `canceled`, and then write the
  courtesy on a row with no `stripe_subscription_id`.
* A subscription opened outside a checkout (in the provider's dashboard) is another subscription.
  Write its id on the row yourself, and its customer's id with it; its events are then followed.
* What the gateway reads is stamped with your clock. Keep the clocks of your servers synchronized: what
  a slow one reads looks older than what a fast one wrote, and has to come again.

**One event at a time for each customer.** `apply_billing_event` reads the row, asks the provider, and
writes the row back. Two events of one customer that run together — two webhooks, or a webhook and the
browser's `verify_checkout` — can each read the same row, and the last to write undoes the other: an
upgrade can be lost that way. This is yours to prevent. Hold one lock per customer around the whole call,
or put the events on a queue that handles each customer's in series:

```python
async def receive(event):
    row = None if event.tenant_id else await store.get_by_customer(event.customer_id)
    tenant_id = event.tenant_id or (row.tenant_id if row else "")
    async with customer_lock(tenant_id):        # yours, shared by every process that applies events
        return await apply_billing_event(event, subscriptions=store, plans=plans,
                                         default_plan_id="starter", gateway=gateway)
```

The row is read again inside the call, under the lock, and so is the subscription: the last to ask is the
last to write. `StripeBillingGateway` gives the provider ten seconds, so the lock lasts no longer. Lock the tenant and not the
provider's customer, because a checkout opened without `customer_id` creates a new one. An `asyncio.Lock`
serves one process; with more, take the lock in the database, on the tenant's id — locking the row does
not cover the first checkout, when there is no row yet.

**After an outage.** The provider gives an event up after a few days, and nothing else will say what was in
it. When your endpoint has been down, or answering with errors, ask again for EVERY subscription that is not
canceled. Do not choose the rows by their date: one paid for until next year may be of a payment that was
refused since, and one that ran out last week may have been cut by a bill that is paid by now.

```python
from dataclasses import replace

from cogno_meter import BillingOutcome, apply_billing_event
from cogno_meter.stripe_gateway import PaymentProviderError

async def sweep(rows):                          # EVERY row of your table, whatever its date or status
    unread = []
    for row in rows:
        if not row.stripe_subscription_id or row.status == "canceled":
            continue                            # nothing at the provider to ask about
        async with customer_lock(row.tenant_id):
            try:
                now = await gateway.read_subscription(row.stripe_subscription_id)
            except PaymentProviderError:
                unread.append(row)
                continue
            outcome = await apply_billing_event(
                replace(now, tenant_id=row.tenant_id), subscriptions=store, plans=plans,
                default_plan_id="starter", gateway=gateway)
        if outcome is BillingOutcome.UNKNOWN_PLAN:
            tell_a_person(row.tenant_id, outcome)
    return unread                               # not asked yet: sweep these again until there is none
```

It costs one question for each subscription, and changes nothing where nothing was lost, so it can also run
every day. What it cannot find is a checkout that was lost: that customer has no row, or has the row of an
earlier subscription. The provider's dashboard lists the events it could not deliver. Send the checkouts
among them again (`checkout.session.*`), and then sweep.

**One subscription for each customer.** A checkout always opens a NEW subscription. A customer who goes
through one while another is live pays for both. The row follows the newer one, so when that one ends
the row says `canceled` while the older is still being paid. This, too, is yours to prevent:

* Before `create_checkout`, read the row. If it has a `stripe_subscription_id` and is not `canceled`,
  open `create_portal` instead and let the customer change the plan there (allow plan changes in the
  portal's settings).
* In those settings, offer only prices that are in `price_map`. The portal sells whatever it lists, and
  a change to any other price is an `UNKNOWN_PLAN`: the customer stays on the plan they had, whatever
  the new one costs, until a person maps the price or changes it back.
* After a checkout, compare the row's `stripe_subscription_id` with the one it had: `APPLIED` does not
  say that it changed. If the checkout replaced one that was not canceled, tell a person: one of the two
  must be ended at the provider.

**The end of a period.** A renewal extends `expires_at` by webhook, so a customer is expired from the
end of the period until that event arrives. To bridge those minutes, ask every question above with a
clock that runs behind: `subscription_active(sub, now=lambda: datetime.now(timezone.utc) - grace)`.

**Money.** The recorded price is what the provider **charged**, when the event says so: a checkout, or an
invoice for the period the subscription is in. For any other event it is the subscription's recurring
price. The catalog's `base_price` is only the fallback, and it is what a checkout with nothing to pay
records. The limits are the catalog's for `event.plan_id`. `evaluate_budget` reads a limit of `0` as "no
limit", so none is ever made up: when the plan is unknown, the customer has no terms to keep and
`default_plan_id` is not in the catalog either, `apply_billing_event` raises `ValueError` and writes
nothing. Put the default plan there.

**An allowance nobody stated is not zero.** `Subscription.monthly_token_limit` is `None` until somebody
states it. `0` says that this customer has no monthly quota; `None` says nothing, so take the plan's
allowance in its place. `evaluate_budget` raises `ValueError` for it, and does not take it for "no limit".
Your column has to keep the two apart: let it hold NULL, and give it no default of `0`.

**The unsafe option.** `zero_limits_for_unknown_plan=True` writes an unknown plan with limits of `0`,
which `evaluate_budget` reads as unlimited usage. Pass it only if you never read limits from the row.
Nothing turns off the question to the provider.

`granted_by` / `granted_at` mark a subscription that was given and not sold. They survive a plan
update and end at the first real checkout.

---

## 7. The exchange rate of the day

`pip install "cogno-meter[fx]"` brings `httpx`, which only the central bank lookup needs.

Build ONE `DailyFxRates` per process, over a durable `FxRateStore` (`get(day)`, `put(day, rate,
source=)`, `latest()`), and stamp `await fx.today()` on each usage row as you write it. A row then
carries the rate that was true when the tokens were spent; reads just multiply. `Bill.provider_cost_brl`
is the other shape — one `PriceBook.usd_brl_rate` over a whole period — and is wrong the moment the
currency moves inside that period.

`resolve(day)` and `probe()` also say where the rate came from. `cogno_meter.fx.LIVE_SOURCES` holds
the sources that are a real quote; anything else is an estimate (`stale`, `fallback`) or a rate you
pinned, and it keeps that name however many times it is read. Probe at start-up and be loud about an estimate: with the lookup blocked, every figure is
converted at `fallback` forever, and nothing else looks wrong. Bound that probe with a timeout, and
when it expires call `seed_fallback()` — otherwise the first metered request repeats the lookup that
just hung.

A zero, a negative number, NaN or infinity is not a rate. From the store or the bank it is refused with
a WARNING and the next step answers; as `fallback` it raises `ValueError`, because nothing comes after
it.

---

## 8. The payment gateway

`cogno_meter.stripe_gateway.StripeBillingGateway` implements `BillingGateway`
(`pip install "cogno-meter[stripe]"`; importing the module does not need the SDK, calling it does).
The five settings are required. `api_key` and `billing_page` may be functions, asked on every call,
for a key that is rotated or an address that changes while the process runs.

**A provider that says nothing.** What one call reads from Stripe has ten seconds in all (`ANSWER_WITHIN`)
and is asked once, with no retry, in a thread of its own: the event loop goes on meanwhile. After that it
is a `PaymentProviderError` whose `error` is `TimeoutError`, and the event ends in an answer that makes it
come again: `NOT_READ_BACK` for an invoice or an update, and for a checkout the exception itself or the
outcome of a price that could not be read. Never answer 200 to one of these. `create_checkout`,
`create_portal` and `create_invoice_item` are not bounded here: they block the event loop for as long as
the SDK waits, 80 seconds for each of three tries unless you give the SDK a client with another timeout.

What is left to the host is authorization, and it cannot be skipped:

* **Before a checkout or a portal**, check that the caller may act for that `tenant_id`.
* **After `verify_checkout(session_id)`**, compare `event.tenant_id` with the caller's own tenant. A
  session id is not a credential, and the event says whose checkout it really was.
* **At the webhook endpoint**, cap the body before reading it — the signature is checked after — and
  answer 400 when `verify_and_parse` raises; the provider sends the event again, for a few days. It raises
  for a bad signature, for a checkout with nothing to pay that cannot be read back, and for a checkout
  that was settled before its subscription was. Each is logged first as `stripe_webhook_refused`, which is
  the only trace if the provider gives up. Watch that line: a request that is not the provider's shows
  there too, as a `SignatureVerificationError`, and so does every event when the signing secret is wrong.
  A blank secret, spaces included, stops nothing and logs nothing at start-up: every event is then refused,
  as a `RuntimeError`.

A checkout returns the browser to `billing_page` with `?success=true&session_id=…`. Posting that id to
`verify_checkout` applies the plan at once; the webhook then repeats the same event, harmlessly. The
answer is `ignored` unless the session sold a subscription, nothing is owed on it, and the subscription
is live when you ask.

**Collecting an overage.** Claim the period in your own store first, then
`create_invoice_item(..., idempotency_key="<something unique to tenant and period>")`. On
`PaymentProviderError` release the claim and retry later with the same key. On `IdempotencyError` do
**not**: the key was already used with a different amount, so the period was sent to be charged once,
the provider will keep refusing this one, and a person has to decide. A currency whose smallest unit is
not one hundredth (yen, won, dinar — the table is `MINOR_UNIT_DIGITS`) raises `ValueError` before
anything is sent.

**What it reads from a webhook.** Enable these on the endpoint; a payment method that takes days needs
the second and third:

| Stripe event | Becomes | Only when |
| --- | --- | --- |
| `checkout.session.completed` | `checkout_completed`, with the plan and the period read back from the subscription | the session sold a subscription, is `paid` or `no_payment_required`, and the subscription has not ended. Otherwise `ignored` |
| `checkout.session.async_payment_succeeded` | the same as a paid `checkout.session.completed` | the session sold a subscription, and it has not ended. Otherwise `ignored` |
| `checkout.session.async_payment_failed` | `ignored` | |
| `invoice.paid` | `invoice_paid`, with the amount and the **latest** period end among the subscription's own lines | that end is in the future. An item somebody added moves no date, however long its period, and neither does a line that gives money back; prorations count on an invoice that has nothing else |
| `invoice.payment_failed` | `payment_failed` | |
| `customer.subscription.updated` | `subscription_updated`, with the status Stripe reports | `active` and `trialing` become `active`; `canceled` and `incomplete_expired` become `canceled`; every other word is money owed: `past_due` |
| `customer.subscription.deleted` | `subscription_deleted` | |
| anything else | `ignored` | |

Every one of them carries when it happened and which subscription it is about. What an invoice or an
update says beyond that is not what the row gets: `apply_billing_event` asks `read_subscription`
(section 6), which reads the subscription from Stripe and logs `stripe_subscription_unread` when it cannot.

* **"Completed" is not "paid".** With a delayed method (a bank slip) the checkout completes first and
  gives nothing. The plan comes days later, with the event that says the payment cleared, or never.
* **A settled checkout carries the subscription as it is when it is read.** `active` and `trialing` give
  the plan; `incomplete` raises, because the payment is known a moment before the subscription changes;
  one that has stopped being paid is recorded as `past_due`, which gives no service and lets the payment
  that ends the debt find its customer.
* **Nothing to pay.** A free trial, or a discount of the whole price, gives the plan for as long as the
  subscription is live: up to the end of the trial, and on from there with the first paid invoice.
* **An unknown price.** A checkout at a price outside `price_map`, or one that could not be read, never
  touches the plan of a customer who has one: it ends as `UNKNOWN_PURCHASE`, and nothing is written.
  `unknown_price_plan_id` is for a customer who has none. An update to such a price names no plan. All of
  them carry `price_known=False`, and those that are written end as `UNKNOWN_PLAN`.
* **A currency it cannot convert** leaves the event without an amount, with a WARNING. The payment
  still counts.
* **A long invoice.** Stripe puts only the first lines in the webhook, and the subscription's own may not
  be among them. The event then has no date, and the date on the row is right all the same: it comes from
  the subscription.

**The unsafe options.** `accept_unpaid_checkout=True` takes a completed checkout at its word, unpaid or
not a subscription at all. `trust_event_status=False` does not read the subscription's status, neither in
an update as it was sent nor on a paid checkout; `read_subscription` always does. Pass neither unless your
own code makes the check.
---

## 9. Before you take real payments

The library decides what an event does to a row. The six below are yours, and nothing fails while one is
missing: a customer is cut, served for nothing or charged twice, and nobody hears of it.

1. **The question and the answer.** `gateway=` is passed on every call. The endpoint answers with an error
   whenever the table in section 6 says so, and a person is told where it says so. Something watches
   `billing_event_not_read_back` and `stripe_webhook_refused`.
2. **The lock and the columns.** One lock per customer, shared by every process, is held around the whole
   call. The store keeps `bought_at`, `terms_at` and `state_at`, and both of the provider's ids.
3. **The sweep and the grace.** `sweep` runs after an outage, over every row. You decided how long a
   customer is still served after `expires_at` while the renewal is on its way: with no grace, a webhook
   that is an hour late cuts somebody who paid.
4. **One subscription for each customer.** A customer with a live subscription is sent to the portal and not
   to a checkout. The portal offers only prices that are in `price_map`. A courtesy over a live subscription
   is refused.
5. **The age of an idempotency key.** Stripe may forget a key once it is 24 hours old. Until then, retry
   an invoice item with the same key. After that the same key charges again, so look first at whether the
   item is already on the customer's account.
6. **A rehearsal in the provider's test mode**, of what generated events cannot prove: a bank slip that clears
   days later and one that never does, a change of plan with an invoice still open, a refund, a dispute. The
   library reacts to neither of the last two. The plan stays until the subscription is ended, so decide who
   ends it.

---

## 10. The ledger: keeping what was used

`cogno_meter.ledger.Meter` writes each call twice: a TOTAL for each company and period (the allowance and the
bill) and a FINE row (the reports and the daily ceiling). Give it:

| Argument | What it decides |
| --- | --- |
| `store`, `events` | a `UsageStore` and a `UsageEventStore`; `events=None` keeps no fine rows |
| `rules=LedgerRules(...)` | `unstamped_rate` (required), which stages are upkeep, system or conversation (`StageRules`), what a room's session looks like (`RoomRules`), which modalities are free by decision |
| `book`, `embedding_model`, `fallback_rate`, `fx` | the prices, the model an embedding is charged as, the rate of a total with no fine row to stamp, and the source of the day's rate |
| `platform_stages`, `platform_tenant` | the stages the platform pays for, and the company they are filed under |
| `facts_of`, `skill_of` | the labels of a turn (`TurnFacts`: persona, tools, whose key); a hook that fails costs a label, never a row |
| `extra_events` | producers of the rows a tool spent; they are priced with the turn and can only charge its company |
| `plan_for`, `hard_limit` | whether `allow()` stops at the allowance. An allowance of `0` is no monthly quota; with no plan, or an allowance that is absent, negative or not a finite number, it is closed |

**No transaction spans the two ledgers.** The totals go first. When a store fails, `LedgerWriteError.failed`
says `"totals"` or `"rows"`, `totals_written` lists the periods that had already advanced, and `rows` carries
the fine rows that were not kept. When `repeatable` is true, make the same call again, with the same ids.

**Usage has an id.** `record_turn(usage_id=...)` names one EXECUTION of a turn, and a row recorded outside one
carries `UsageEvent.usage_id`. What a ledger already holds is not counted again, so a retry after a lost
answer and a message delivered twice cost nothing. Do not use the message's id where a message can be executed
twice: the second run spends too, and is refused under the first one's id. `unidentified_writes=True` takes
usage with no id, and counts it as often as it is reported.

**A durable store** implements the two protocols. Take the rules from the library rather than writing them
again: `maintenance_exclusion_sql`, `like_prefix_pattern`, `spend_order_key`, `brl`.

* `claim_overage_billing` is one conditional write in the database, and answers a boolean. Only the literal
  `True` is a claim won, and it is what keeps a period from being charged twice.
* `add_once` records the ids and moves the total in one transaction. `record_many` skips a
  `(tenant_id, usage_id)` it already holds. Both refuse an id that comes back with another amount.

**A component that spends outside a turn** receives a `UsageRecorder` (`require_recorder(meter,
component="...")`) and never a bare store. `record_outbound(meter.record_events, tenant_id=..., stage=...,
text=...)` counts a message that left without a turn: it stores the length of the text and never the text,
and it does not raise.

**A row that was lost.** A fine row the store did not take cost money and is in no sum. Read as zero, it
lets a company spend without end, so the daily ceiling asks the METER (`daily_spend_brl`, `daily_tokens`)
and not the store:

* for `unknown_for_s` after the loss the answer is `None`, and `None` has to refuse the turn. It is five
  minutes unless you say otherwise, and a day at most;
* after that, what the row cost is added to what the store answers, until the row is written or a day old.
  The company is served again, up to its ceiling and no further.

**With more than one process, that is not enough.** Only the process that lost the row knows of it. Any
other reads the store, where the row is zero. While the fine ledger takes nothing, EACH process serves a
company up to its ceiling, and a process that lives for one turn never refuses at all. The library cannot
tell them: neither store has a place to write it. This is yours to close. Put `LedgerWriteError.rows` where
every process looks, in something that does not fail together with the ledger, and have the ceiling ask both:

```python
async def spend_of_the_day(meter, lost, tenant_id, identity_id=None):
    if await lost.holds(tenant_id):             # yours: the rows nobody has written yet
        return None
    return await meter.daily_spend_brl(tenant_id=tenant_id, identity_id=identity_id)
```

Then write the rows with `record_events(rows, tenant_id=...)`, one call for each company and with the ids
they came back with: what the totals already hold is not added again. (Those of `platform_tenant` go through
`record_unbilled_events`, because no total counts them.) A process that lost a row and did not write it
itself goes on adding it until the day is over, which is too much and never too little.

---

## 11. The guard: ceilings, quota and overage

`cogno_meter.guard.BudgetGuard` says whether a turn may run, and `OverageBiller` charges the excess of a
closed period. What each option gives up is in [`GUARD.md`](GUARD.md).

| You provide | For |
| --- | --- |
| `tenants.get(id)`, `subscriptions.get(id)`, `identities.get(tenant, user)` | the settings, the contract, the contact's own ceiling |
| `events.daily_spend_brl(...)`, `events.daily_tokens(...)` | what the last day cost: the `Meter` of section 10. With several processes, an object that asks the way that section shows. `None` is "not known", and refuses |
| `usage.total(id, period)` | the tokens of the month: the `UsageStore` |
| `plan_id_of`, `is_expired`, `period` | the plan and the clock of your subscriptions |
| `render(reason, tenant)` | the sentence a person reads, in the tenant's language |
| `audit`, `alert`, `on_degraded` | your trail and your alarms; a failure there never changes a verdict |

To charge an overage, also:

| You provide | For |
| --- | --- |
| `meter`, the first argument | the bill, the split by key and the claim: the `Meter` of section 10 |
| `terms_of(tenant_id, period)` | the `PeriodTerms` a period ran under. Write them down EVERY month, for every tenant that has a subscription: a month without them is listed, and never charged |
| `charge_of(tenant_id, period)` | the item id of a charge already made, from your audit or from the provider; `None` when there is none |
| `gateway.create_invoice_item(...)` | the provider; raise `ChargeRejected` only when it ANSWERED that nothing was created |

Before you pass `charge=True`:

1. Run the rehearsal, and read `would_charge`, `terms_unavailable` and `unsettled`.
2. Decide who looks at `unsettled` and `terms_unavailable` after each run, and how they release a claim.
3. Do not turn a timeout into `ChargeRejected`: it gives the period back, and the next run may charge it again.

---

## 12. The reports: telling what was spent

`cogno_meter.reports` reads the stores you already gave the ledger. Its contract is [`REPORTS.md`](REPORTS.md).
Give `CostReports`:

| Argument | What it decides |
| --- | --- |
| the ledger | the `UsageEventStore` of section 10, or any object with its five reads (`SpendReads`) |
| `rules` | the SAME `LedgerRules` the store was given |
| `reach_of` | whose figures a role sees: `Reach.EVERYONE`, `Reach.OWN`, or nothing |
| `tz_name` | the zone a day is read in; a callable is asked on every report |
| `people`, `rooms`, `room_prefix_of` | the names behind the ids, and what the sessions of a room start with |
| `search_name`, `search_room_name` | how near a typed name may be, and which room a sentence leaves out; without them only an equal name, and nobody reads the sentence |

**Who is asking comes from your session.** `tenant_id`, `role`, `caller_id` and `in_shared_room` are never
filled from what a model wrote. `user_id`, `person` and `group` are, and they only narrow a report.

**An argument that was left out is `None`.** A tool whose schema writes `""` for it turns it into `None`
first: a blank `user_id` or `person` is refused, because it says that a person was meant and not who.

**Show the status, not only the text.** `UNREAD` is a read that failed: do not draw it as a zero, and do not
let a model summarize it as "nothing was spent".

**Read the total and the lines of one instant, if your store can.** Two statements with a turn written
between them do not add up. The report asks once more, and then says that it was not measured. One snapshot
for all the statements of a `spend_breakdown` keeps that rare: only the parts of a line are another call.

**An id can be a phone number.** Over a messaging channel the ids of people, conversations and rooms are
addresses. They stay out of every report unless `raw_ids=True`.

The two directories and the audit trail answer for ONE company per call. A row that carries another
company's `tenant_id` is left out of a directory, and fails the reading of a trail. A page of the trail may
be shorter than the one that was asked for; an empty one is its end.
