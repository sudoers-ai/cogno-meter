# Changelog

## Unreleased

### Added

- **Subscriptions** (`cogno_meter.subscriptions`, `cogno_meter.billing_events`): the row, the store
  port, one definition of "live" (status AND period), and `apply_billing_event`. The charter widens:
  the library owns the subscription's shape and rules; `default_plan_id` is required.
  - The order of webhooks is not trusted. An invoice, paid or failed, and an update are only the news that
    something changed: `apply_billing_event` asks `BillingGateway.read_subscription` what the subscription
    is now and writes that. An old bill paid late neither shortens nor cuts what was bought since, and
    paying the older of two bills gives nothing. With no `gateway=`, or no usable answer, nothing is
    written: `NOT_READ_BACK`, a WARNING (`billing_event_not_read_back`), and the host answers with an error.
  - An event about another subscription neither cancels nor reactivates, older facts do not overwrite a
    newer state, and only a new checkout brings a canceled customer back. The row keeps three times for it
    (`bought_at`, `terms_at`, `state_at`), which a durable store must persist.
  - The answer is a `BillingOutcome`, true for `APPLIED` alone. A plan nobody can name — not in the
    catalog, or at a price the gateway could not name or read — never replaces the one the customer has:
    a change to one is an `UNKNOWN_PLAN`, and a purchase of one is an `UNKNOWN_PURCHASE`, which writes
    nothing. The host answers both with an error.
  - An invoice paid for a subscription that is canceled gives nothing, and says so: `PAID_BUT_ENDED`.
  - `plans` is required too. With no catalog to take a limit from, it raises `ValueError` instead of
    writing `0`, which means "no limit".
  - `zero_limits_for_unknown_plan` undoes that last rule and is marked UNSAFE. No option turns the question
    to the provider off.
  - The guide has the sweep to run after an outage: every subscription that is not canceled is asked for
    again, whatever its date.
  - The guide ends with what a host has to have in place before it takes real payments.
- **`DailyFxRates`** (`cogno_meter.fx`, extra `fx`): one USD→BRL rate per UTC day, to stamp on a usage
  row as it is written. The fixed fallback rate is required. An estimate is reported as one on every
  read, and a zero, negative, NaN or infinite rate is refused at every step.
- **`StripeBillingGateway`** (`cogno_meter.stripe_gateway`, extra `stripe`): checkout, portal, webhook
  and invoice item. Every setting is a required argument; a failed call raises `PaymentProviderError`
  with the SDK's error class and code, never its text.
  - A checkout gives a plan only when it sold a subscription, nothing is owed on it and the subscription
    is live at the provider, both in the webhook and in `verify_checkout`. A payment that clears days
    later (a bank slip) gives it then; a free trial and a discount of the whole price give it at once.
  - A webhook the provider has to send again raises, and is logged first (`stripe_webhook_refused`): a bad
    signature, a subscription that cannot be read, a payment that cleared before its subscription changed.
  - A webhook secret made of spaces is no secret: it is refused as not configured, like an empty one.
  - `read_subscription` answers the subscription's status, plan, period and pending cancellation as Stripe
    has them now, stamped with the time it asked. An invoice too long for its webhook changes nothing.
  - A provider that says nothing holds an event for ten seconds and no more (`ANSWER_WITHIN`). What is read
    is asked once, in a thread, with the key of its own gateway; the failure is a `TimeoutError` in
    `PaymentProviderError`, and the event is never taken for applied.
  - An invoice's event carries the latest period end among the subscription's own lines, when that is in
    the future; an item somebody added pays for no time, and neither does a credit.
  - Currencies whose smallest unit is not one hundredth are refused (`MINOR_UNIT_DIGITS`).
  - `accept_unpaid_checkout=True` and `trust_event_status=False` undo the checks and are marked UNSAFE.

- **The ledger** (`cogno_meter.ledger`): the book of what was used. A `Meter` turns the calls of a turn,
  and usage spent outside one, into priced rows, and writes them for the ONE company it is given.
  - A row of another company refuses the whole call, and so does an amount that is NaN, infinite, negative,
    a boolean or absurdly large: nothing is written.
  - Usage has a `usage_id` and is counted once, however often it is reported.
  - A store that fails raises `LedgerWriteError`: which of the two ledgers had already advanced, whether the
    call can be made again, and the rows that were not written.
  - A lost row is never read as zero by the process that lost it. The daily ceiling asked through the `Meter`
    answers `None` for five minutes (`unknown_for_s`), and then adds what the row cost. Another process does
    not know of it: the guide says how to share the rows.
  - `Meter.allow` reads an allowance of `0` as "no monthly quota", like `evaluate_budget`. One that is absent,
    negative or not a finite number is closed.
  - The readers cut the rows by day, person, model, persona, room and skill, and give the total of the whole
    window beside the lines they show. In-memory stores are included; a durable one implements `UsageStore`
    and `UsageEventStore`.
  - What decides an amount has no default: the price book, the model an embedding is charged as, and the
    rates of a row and of a total that carry none.
- **The guard** (`cogno_meter.guard`): what a tenant may spend, and what is charged when it spends more. The
  stores, the clock, the texts and the payment provider are injected.
  - `BudgetGuard` is the gate before a turn: daily ceilings of money and tokens for a tenant and for a
    contact, the monthly quota, the subscription, and an optional second limit past a crossed ceiling. What
    cannot be checked is refused, with an `UnverifiedReason`. `GuardPolicy` names every way to be less
    strict, and `on_ledger_failure` has no default.
  - `PlanDefinition` and `PlanCatalogue` hold a plan and the lookup; `token_cap`, `runtime_limits` and
    `is_premium_subscription` answer from them.
  - `OverageBiller` charges the excess of a closed period as one invoice item, at most once for each tenant
    and period, by the terms of that period (`PeriodTerms`) and never by today's. The terms have to be
    written down every month. Without `charge=True` it only rehearses.
  - Money nobody can vouch for is reported under `unsettled` on every run: a claim with no known charge behind
    it, and a debt whose subscription was deleted (`ContractGone`).
  - `top_group_spend` ranks the group rooms that cost the most.
- **The reports** (`cogno_meter.reports`): what a company spent, and what each person in it did, told to
  whoever may know it. They read the ledger's store and answer in text and in figures.
  - `CostReports` cuts a window by day, conversation, person, room, model or persona, and reports by stage, by
    largest spender and by one person. Every report names ONE company, and whose figures a role sees is a
    check the caller hands in: only a clear answer of it opens anything.
  - A report asked for about a person is about that person, or is refused. `None` is the company as a whole; a
    blank `user_id` or `person` is refused.
  - So is one asked for about a group or about some days: a report that cannot be narrowed to them says so, and
    never answers with the whole company's.
  - Who sees only their own figures does not learn which rooms the company has: a group is looked for among
    the rooms they used in that window, and any other name gets one sentence, after the same reads.
  - A group that the person asked to leave out is not the one that is read, by its name or by its id, when the
    search for a room reads the sentence and answers `LEFT_OUT`. Nor is one asked for by its id, when that
    search does not find it by its own name. Without that search nobody reads the sentence, and the group is
    read.
  - For who sees everybody, a name that is only near somebody's is answered with a question that names up to
    three people.
  - A read that failed has the status `UNREAD` and no figures, never a zero. So has a cut whose lines cannot
    make its total, after a second reading: a turn may be written in the middle of the first.
  - What is left out is said: the lines past the limit (`more`) and the parts of a line past it
    (`series_more`), each with what they add up to. A window ends today, so a month that is running has no
    line for the days to come.
  - `answer_cost_question` turns the arguments of a language model's cost tool into one report. The person's
    own words win over the model's argument, and what one person spent is not said in a shared room.
  - `TrailReports` reads an audit trail back with the kind of each party and the listed fields of the detail;
    ids and whole details need `OpenView`. Only an empty page is the end of a trail.
  - `redact_secrets` masks what a key introduces, in JSON inside JSON too, the password of an address, a
    bearer token and a PEM block, at a cost in proportion to the length of the text.
- **`docs/GUARD.md`** and **`docs/REPORTS.md`**, the contracts of the guard and of the reports.
- **`LOGGING.md`** lists the events of the ledger, of the guard and of the reports, and tests compare the
  lists with the code.

### Changed

- **In a room the cut by session is refused like the other cuts by person**, with the same sentence, and with
  `own_totals_in_rooms=True` too. Each of its lines was what one person spent and, with `raw_ids=True`, an id
  that is often made of their address. In private it is answered as before.
- **A search for a name handed to the reports is called with `near`** (`SearchName`), and has to take it:
  `search_name(query, entries, said=..., near=...)`. It is `True` for who sees everybody and `False` for who
  sees only their own figures, and then only a whole registered name, or an id, may be `"sure"`. A search
  that does not take it is a search that failed, so it finds nobody.
- **`Subscription.monthly_token_limit` defaults to `None`, and no longer to `0`.** `0` is read as "no
  monthly quota", so a subscription that declared nothing was an unlimited one. `None` is an allowance
  nobody stated: `evaluate_budget` refuses it, and a gate of your own takes the plan's. A durable store
  needs a column that can hold NULL, with no default of `0`.
- **A damaged number no longer decides a limit or a charge.** NaN, an infinity, a negative, a boolean and
  numeric text raise `ValueError`, naming the field, in `evaluate_budget`, `compute_bill`, `meter`,
  `PriceBook` (when it is built), its per-record costs and token counts, and `create_invoice_item`.
  Before, NaN was under every ceiling and a negative count was a credit.
  - `evaluate_budget` can raise now. A budget below zero is refused instead of read as "no limit": pass
    `None` or `0`. A spend or a usage of `None` means "not measured", accepted only where no ceiling is set.

## 0.1.1 — 2026-11-06 — release to PyPI of the changes merged since 0.1.0

- fix(pricing): o chão que nunca podia disparar — o livro guarda o nome NU, e o que ninguém sabe cobrar passa a ser NOMEADO (#18)
- fix(pricing): gpt-5.6 lê-se na célula certa — Standard, contexto curto — e o silêncio sobre a taxa de cache passa a ser uma decisão escrita (#17)
- feat(pricing): o desconto de cache do provider entra no CUSTO — e o modelo que não foi medido paga cheio (#15)
- fix(metering): enforce parity for uncatalogued modalities and fix billable_tokens fallthrough
- feat(pricing): gpt-4o-mini-tts ganha taxa DECLARADA (era piso silencioso + aviso por turno) (#14)
- fix(pricing): an uncatalogued cloud model metered as FREE — on every provider
- fix(pricing): grok rates were over-reporting up to 6x; keep the retired ids, reprice them

## 0.1.0 — 2026-07-25

First public release on PyPI.

Usage metering + pricing/overage for the Cogno cognitive pipeline — cross-modality (LLM/embedding tokens + STT/TTS chars) billable-token accounting against a plan allowance
