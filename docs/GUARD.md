# `cogno_meter.guard`

What a tenant may spend, and what is charged when it spends more. The rest of the library is
arithmetic over numbers you hand in; this package also reads your stores, through small protocols,
and decides.

| Module | What it owns |
| --- | --- |
| `ceilings` | The pre-turn gate: four daily ceilings, the monthly quota, the subscription, and the second limit past a crossed ceiling. |
| `plans` | The shape of a plan, the daily token share, the catalogue lookup, the premium predicate. |
| `overage` | The excess of a closed period as one invoice item, at most once. |
| `group` | The group rooms that cost the most. |

Yours: the plan values, the stores, the clock and the period, the texts people read, the payment
provider, the list of exempt tenants.

## The gate

```python
guard = BudgetGuard(
    tenants=tenants, subscriptions=subscriptions, identities=contacts,
    events=ledger, usage=monthly_usage,
    catalogue=PlanCatalogue(plans, fallback_id="starter"),
    policy=GuardPolicy(on_ledger_failure=OnFailure.REFUSE),
    plan_id_of=live_plan_id, is_expired=has_expired, period=open_period)

decision = await guard.authorize_turn(tenant_id, contact, ctx=ctx)   # or QuotaExceededError
```

`plan_id_of` is asked on every turn, with `None` when the tenant has no subscription; an id the
catalogue does not know runs on the fallback plan. A store is any object with `get`. The ledger
answers `daily_spend_brl` and `daily_tokens` over the last 24 hours, and `usage.total` the period.

1. The plan is the **floor** of every ceiling, resolved at each read. A tenant's or contact's own
   value wins where the plan lets it, and only lowers a ceiling the plan fixed.
2. The **token** ceilings are a share of the monthly quota and refuse.
3. The **tenant's money** ceiling degrades first when `degrade_multiple` is above 1: the turn runs on
   the cheapest models until `ceiling × multiple`, then it is refused. Every other limit refuses.
4. The strictest crossed limit speaks. A limit that is waived for this turn (the quota of an exempt
   tenant; a stopped plan or an empty quota on a maintenance turn) does not waive the others.
5. A monthly allowance of `0`, in the contract or in the plan, is **no monthly quota**, the reading of
   `cogno_meter.evaluate_budget`: the gate does not stop at it and nothing is charged past it. An
   allowance nobody stated is `None`, as in a `cogno_meter.Subscription` that was given none, and the
   plan's applies. The daily ceilings hold in both cases. A store that writes `0` where nobody stated
   anything needs `zero_terms_mean_plan=True`.

**What cannot be checked is refused**, with an `UnverifiedReason`. An answer that is not a number
(`None`, NaN, infinite, negative, a boolean, text) never passes, whatever the policy.

`GuardPolicy` names every way to be less strict:

| Option | Default | What the other value gives up |
| --- | --- | --- |
| `on_ledger_failure` | none, you choose | `ALLOW`: while the ledger is down there is no ceiling at all. |
| `on_identity_failure` | `REFUSE` | `ALLOW`: a contact whose record failed may have no money ceiling for the turn. |
| `without_contact_records` | `False` | `True`: a guard with no `identities` store never applies the ceiling saved on a contact's record. |
| `on_unknown_tenant` | `REFUSE` | `ALLOW`: a turn of an unknown tenant runs with no ceiling. |
| `raise_store_errors` | `False` | `True`: the exception of the tenant or subscription store reaches the caller, with its text. |
| `lenient_records` | `False` | `True`: a mistyped ceiling counts as no ceiling. |
| `zero_terms_mean_plan` | `False` | `True`: a negotiated zero is replaced by the plan's value. |
| `clamp_excluded_spend` | `False` | `True`: an excluded amount larger than the total zeroes the spend. |
| `waived_limit_hides_ceiling` | `False` | `True`: a waived limit also lifts the daily ceiling crossed on the same turn. |
| `degrade_multiple` | `1.0` | Above 1: how far past its ceiling a tenant is still served. |
| `highest_degrade_multiple` | `None` | Above `degrade_multiple`: a tenant's setting can stretch a ceiling its plan fixed. |

It is a gate, not a reservation: turns authorized at the same instant read the same spend.

## Overage

```python
biller = OverageBiller(
    meter, subscriptions, gateway, terms_of=terms_of_period, customer_of=customer_of,
    closed_period=last_closed_period, exempt=platform_tenants, currency="eur",
    charge_of=find_charge,             # the item id of a charge already made, or None
    charge=True)                       # omitted: a rehearsal, nothing is charged or claimed
result = await biller.bill_all(tenant_ids)
```

**A period is charged by its own terms.** `terms_of(tenant_id, period)` answers the `PeriodTerms` the
period ran under. The subscription row only holds today's, so you MUST write them down EVERY month, for
every tenant that has a subscription, and again whenever a contract changes. The month of a contract that
did not change needs its terms too: without them the closed month is listed, and never charged.

```python
from cogno_meter.guard import PeriodTerms


async def write_terms(tenant_ids, period):          # on the first day of EVERY month, and on a change
    for tenant_id in tenant_ids:
        sub = await subscriptions.get(tenant_id)
        if sub is not None:
            plan = catalogue.get(sub.plan_id)
            await terms.put(tenant_id, PeriodTerms.of(sub, plan, period=period))


async def terms_of_period(tenant_id, period):       # what the biller asks
    return await terms.get(tenant_id, period)
```

`period` is the open one: a month that closed without its terms cannot be written from today's contract.
`None` for a tenant with a subscription, an error or the terms of another period raise
`PeriodTermsUnavailable`: nothing is charged, the period stays chargeable, and the run lists the tenant
under `terms_unavailable`. `charge_at_current_terms=True` charges every period by today's contract, so a
tenant that moved to a smaller plan pays for usage its allowance covered.

**At most one charge per `(tenant, period)`.** The claim is one conditional write in your store,
taken before the provider is called, and it is given back only when nothing was created:

| What the gateway did | The claim | The run |
| --- | --- | --- |
| Returned an item id | kept | charged |
| Raised `ChargeRejected` (the provider answered that it created nothing) | given back | failed, tried again next run |
| Raised a conflict on the idempotency key | kept | nothing charged now: this period was charged before |
| Raised anything else (timeout, lost connection) | **kept** | `OverageUnsettled`, listed under `unsettled` |
| Rejected it, and the claim could not be given back | **kept** | the same |
| Nothing: the claim was held already and `charge_of` knows no charge | **kept** | the same, on every run |
| Nothing: the subscription was deleted, and the period owes by its own terms | not taken | `ContractGone`, listed under `unsettled` on every run, and in a rehearsal |

The three rows before the last are money that may or may not have been charged. Look the item up at the provider by
`overage_key(tenant_id, period)`; if it is not there, release the claim in your store and the next
run charges it. `release_on_unknown_outcome=True` releases it by itself: a provider keeps an
idempotency key for a limited time, so a later run can then charge the customer a second time.

A process killed between the claim and the answer leaves a claim too. The next run finds it held and
asks `charge_of(tenant_id, period)`, from your audit or from the provider: an item id means it was
billed. While another run is still sending, the answer is `None` as well, so look before you release.
`claim_proves_charge=True` does without the question, and a period lost that way is never collected.

**A deleted subscription does not settle what it owed.** The terms of the period say what that is, and there
is no row left to say who pays. The line `overage_contract_gone` has the amount. Look the item up first, then
put the row back with its customer, or collect it by hand and have `charge_of` answer for it. To give the debt
up, write the terms of that period with a price of `0`. A tenant with no subscription and no terms for the
period owes nothing that anybody can know, and is not listed.

* A `0` in the contract is a zero: a price of zero is never charged, and an allowance of zero is no
  monthly quota, so there is nothing to be over. `zero_terms_mean_plan=True` reads it as "not stated".
* A period is `YYYY-MM`, and one that is still open is refused (`charge_open_period=True` charges it
  and never bills the rest of it).
* Usage run on the tenant's own provider key costs `own_key_overage_factor` of the price, from
  `own_key_since` on. If the split cannot be read, or is empty for a period that has usage, nothing is
  charged (`empty_split_is_full_price=True` charges the full price for the empty one).
* The amount is rounded half-up to the cent once. `estimate_overage_brl` uses the same functions, so
  a screen and an invoice agree.

## Group rooms

`top_group_spend` ranks the rooms of a tenant. It overlaps any ranking by contact: never add the two.
`measured: False` means the ledger did not answer, not that nothing was spent.
