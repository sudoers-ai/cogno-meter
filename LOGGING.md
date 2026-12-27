# Logging — convenção desta lib

Esta biblioteca **emite** logs; o **host configura** (handlers, formato, nível,
contexto de tenant). Regras:

1. Use `logging.getLogger(__name__)` no topo do módulo. Nada de handlers,
   formatters, `basicConfig` ou um `get_logger` próprio.
2. Mensagem = só o fato de domínio, em `key=value`, sempre lazy:
   `logger.debug("event=meter total_tokens=%d overage_tokens=%d", t, o)`.
   NÃO coloque tenant_id / timestamp / channel na mensagem — o host injeta
   via contextvars + Filter no root logger (carimbado em todo LogRecord).
3. Níveis:
   - **ERROR**  → nunca aqui; erro fatal vira exceção e propaga (host loga ERROR).
   - **WARNING**→ condição recuperada/tratada (fallback, parse coercion, verify falho).
   - **INFO**   → marco caro e raro; NÃO happy-path por request.
   - **DEBUG**  → trace de fidelidade total (cálculos). DEV-ONLY, jamais ligado
                  em produção multi-tenant. Redija secrets (apikey).
4. Controle de nível é por pacote: `logging.getLogger("cogno_meter").setLevel(...)`.

O host anexa o handler (TenantFilter + JsonFormatter) ao root logger real;
veja `cogno/core/logging.py` no host como referência.

## Notes specific to cogno-meter

The arithmetic is **pure** (data in, `Bill`/cost out): the caller logs the result, and what is logged
here is DEBUG (rate resolution, cost per modality) plus a WARNING when the price book cannot price a
model. The subscription rules log one thing: an event they did not apply because nobody could say what the
subscription is now.

That one and what reaches the network are these, and **an exception is always logged by its class name, never by
its text** — that text is written by somebody else (a remote server, a database driver) and may carry
an address or a credential:

| Event | Level | Fields | Meaning |
| --- | --- | --- | --- |
| `fx_ptax_ok` | INFO | `requested`, `quoted`, `rate` | the day's quote was fetched (once per day) |
| `fx_ptax_error` | WARNING | `day`, `error` | the central bank could not be read |
| `fx_ptax_unavailable` | WARNING | `reason` | the `fx` extra is not installed |
| `fx_lookup_failed` | WARNING | `error` | a store or fetcher raised; the next step answers |
| `fx_rate_refused` | WARNING | `step` | the store or the fetcher answered something that is not a rate; the next step answers |
| `fx_stale_rate` | WARNING | `day`, `rate` | no quote for the day: the last known rate is used |
| `fx_fallback_rate` | WARNING | `day`, `rate` | nothing known: the fixed rate is used |
| `billing_event_not_read_back` | WARNING | `kind`, `reason` | an event was not applied and has to come again (`NOT_READ_BACK`). `reason` is `no_gateway`, `unusable_answer`, `older_answer` (older than the row), or the class of the exception. No id is logged. Count it: while it lasts, no renewal is recorded |
| `stripe_subscription_unread` | WARNING | `error`, `code` | Stripe did not answer what a subscription is now: the SDK's class and code, or `TimeoutError` when it said nothing for ten seconds |
| `stripe_price_unmapped` | WARNING | — | a checkout's price is not in `price_map` |
| `stripe_checkout_ignored` | INFO | `reason` | a checkout gave no plan: `not_a_subscription`, `not_paid`, `payment_failed` (a delayed payment that never cleared), `subscription_not_live` (it ended, or the browser came back while it is not live) |
| `stripe_currency_unsupported` | WARNING | `currency` | an event's amount is in a currency that is not converted; it is left out |
| `stripe_webhook_refused` | WARNING | `operation`, `error`, `code` | a webhook is answered with an exception, so the provider sends it again for a few days. When it gives up, this is the only trace of the event. A request that is not the provider's is here too, as a `SignatureVerificationError` |
| `stripe_plan_unresolved` | WARNING | `error` | a checkout's subscription, or its price, could not be read back |

`PaymentProviderError` follows the same rule in what it **raises**: the SDK's class and code, with
nothing chained to it.

## The ledger (`cogno_meter.ledger`)

Every event of the ledger is a WARNING: something was recovered from, or is about to be raised. No line
names a company, a person or an amount, and an exception appears by its class only. The one exception to
the first half is `identity`, which carries what the caller's own `digest` returned, or `-`.

| Event | Fields | Meaning |
| --- | --- | --- |
| `ledger_write_failed` | `failed`, `totals_written`, `rows_missing`, `error` | a store refused a write; `LedgerWriteError` follows with the same facts, and the rows |
| `ledger_write_interrupted` | `failed`, `totals_written`, `rows_missing` | the task was cancelled in the middle of a write; the cancellation goes on |
| `ledger_labels_unread` | `error` | a hook that labels a row (persona, skills, whose key) failed; the row is written without that label |
| `ledger_rate_unavailable` | `error` | the exchange rate could not be read; the row carries none |
| `ledger_rate_refused` | `reason` | the source answered something that is not a rate; the row carries none |
| `ledger_provider_cost_unread` | `store` | the totals store does not keep the provider cost; the bill shows zero for it |
| `overage_claim_unsupported` | `store` | the totals store has no claim to take, or answered something other than `True` or `False`; the overage is not claimed |
| `outbound_usage_record_failed` | `stage`, `error` | a message left and its row was not written |
| `entry_date_unreadable` | `identity` | a stored date could not be read and counts as absent |

## The events of `guard/`

`cogno_meter.guard` reads stores and decides, so it does log. `tests/unit/test_guard_log_events.py`
compares this table with the code, both ways.

- A line never carries the text of an exception (only its class), a contact id (only the digest the
  deployment injects), a customer id, a room id, or a text somebody else wrote.
- `ceilings` and `group` run inside a request, where the host stamps the tenant on the record. The
  overage run walks many tenants outside any request, so its lines carry `tenant=` and `period=`.

| Event | Level | When |
| --- | --- | --- |
| `budget_unverified` | WARNING | A turn was refused because something could not be checked; `reason` names it. |
| `budget_ledger_error` | WARNING | A spend or token count failed or was not a number; `refused` says what followed. |
| `budget_identity_error` | WARNING | The contact's record could not be read. |
| `budget_excluded_spend_error` | WARNING | The excluded spend was unusable, so nothing was excluded. |
| `budget_spend_excluded` | INFO | Part of the day's spend is not the tenant's to pay. |
| `budget_token_ceiling` | WARNING | A daily token ceiling refused a turn. |
| `budget_degraded_over_ceiling` | WARNING | A turn was served past the tenant's daily ceiling. |
| `budget_degrade_exhausted` | WARNING | The ceiling and its allowance are spent; the turn was refused. |
| `budget_quota_exempt` | INFO | An exempt tenant is past its monthly quota. |
| `budget_on_the_house` | INFO | A maintenance turn ran at the platform's cost. |
| `budget_maintenance_despite_plan` | INFO | A maintenance turn ran on a stopped plan. |
| `budget_warn` | WARNING | A ceiling or the quota is 80% spent. |
| `budget_audit_failed` | WARNING | The audit sink raised. |
| `budget_hook_failed` | WARNING | An injected function raised or answered blank; `hook` names it. |
| `overage_skip_platform_tenant` | INFO | An exempt tenant was not billed. |
| `overage_skip_no_customer` | WARNING | A billable tenant has no customer at the provider. |
| `overage_skip_no_allowance` | WARNING | A priced contract states no allowance, so nothing was billed. |
| `overage_terms_unavailable` | ERROR | The terms of the period could not be had; the period was not charged. |
| `overage_origin_reconcile` | INFO, WARNING | The two ledgers disagree; WARNING when the split is impossible. |
| `overage_origin_unavailable` | ERROR | The split by key could not be read, or was empty; the period was not charged. |
| `overage_dry_run` | INFO | What a charge would be; nothing was charged or claimed. |
| `overage_already_billed` | INFO | The claim was taken before. |
| `overage_billed` | INFO | An invoice item was created. |
| `overage_charge_failed` | ERROR | A charge failed and the period was given back. |
| `overage_unsettled` | ERROR | A charge has an unknown outcome, or its claim could not be given back. The claim stays until somebody looks it up. |
| `overage_claim_without_charge` | ERROR | The claim was taken before and no charge is known for it: the run that took it died. |
| `overage_contract_gone` | ERROR | The period owes money by its own terms, no charge is known for it, and the subscription was deleted. |
| `overage_idempotency_conflict` | ERROR | The provider holds this key with other parameters. |
| `overage_tenant_failed` | WARNING | One tenant failed; the run went on. |
| `overage_audit_failed` | WARNING | The audit sink raised after a charge. |
| `overage_run_done` | INFO | The counts of a whole run. |
| `billing_groups_read_failed` | WARNING | The room ranking could not be read. |

## The reports (`cogno_meter.reports`)

Every event of the reports is a WARNING: a read failed, and the answer says that it was not measured. No
line names a company, a person or an amount, and an exception appears by its class only: the text of a
driver's error carries hosts, users and values. `tests/unit/test_reports_logging.py` compares this table
with the code, both ways.

| Event | Fields | Meaning |
| --- | --- | --- |
| `cost_report_failed` | `error` | the ledger refused a read, or answered something that is no amount; the report has no figures |
| `report_last_day_unread` | `error` | the spend of the last 24 hours could not be read; its line says so and the rest of the summary stands |
| `report_directory_unread` | `directory`, `error` | `people`, `rooms` or `entry_date` could not be read; a name is written as not read, and a search by name is not answered |
| `report_name_search_failed` | `error` | the search for a typed name failed, named nobody on the list, or did not find a room by the name it is registered with; nobody was looked up |
| `trail_report_failed` | `error` | the audit trail could not be read, or answered with a row of another company; nothing of it is shown |
