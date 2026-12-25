# `cogno_meter.guard`

What a tenant may spend, and what is charged when it spends more. The rest of the library is
arithmetic over numbers you hand in; this package also reads your stores, through small protocols,
and decides.

| Module | What it owns |
| --- | --- |
| `plans` | The shape of a plan, the daily token share, the catalogue lookup, the premium predicate. |

Yours: the plan values, the stores, the clock and the period, the texts people read, the payment
provider, the list of exempt tenants.
