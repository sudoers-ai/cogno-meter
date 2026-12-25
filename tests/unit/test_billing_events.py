"""What a payment provider's event does to a subscription. No provider here: events are made by hand."""

from __future__ import annotations

from dataclasses import replace

import pytest

from cogno_meter import (
    EVENT_CHECKOUT_COMPLETED,
    EVENT_IGNORED,
    EVENT_INVOICE_PAID,
    EVENT_PAYMENT_FAILED,
    EVENT_SUBSCRIPTION_DELETED,
    EVENT_SUBSCRIPTION_UPDATED,
    BillingEvent,
    BillingOutcome,
    BudgetInputs,
    InMemorySubscriptionStore,
    Plan,
    Subscription,
    apply_billing_event,
    evaluate_budget,
)

PLANS = {"starter": Plan(name="Starter", monthly_token_limit=10, overage_price=0.0, base_price=0.0),
         "gold": Plan(name="Gold", monthly_token_limit=1_000, overage_price=0.5, base_price=30.0),
         "silver": Plan(name="Silver, monthly", monthly_token_limit=500, overage_price=0.7, base_price=10.0)}

CURRENT = Subscription("acme", "gold", name="Gold", status="active", monthly_token_limit=1_000,
                       overage_price=0.5, price_brl=30.0, expires_at="2030-01-01T00:00:00+00:00",
                       cancel_at_period_end=True, stripe_customer_id="cus_1",
                       stripe_subscription_id="sub_1", granted_by="admin", granted_at="2029-01-01")


APPLIED, UNKNOWN = BillingOutcome.APPLIED, BillingOutcome.UNKNOWN_PLAN
UNSOLD = BillingOutcome.UNKNOWN_PURCHASE


def at(day):
    return f"2030-01-{day:02d}T00:00:00+00:00"


def said(kind, day=None, **fields):
    """An event about the stored subscription, on a given day."""
    return BillingEvent(kind, **{"customer_id": "cus_1", "stripe_subscription_id": "sub_1",
                                 "occurred_at": at(day) if day else "", **fields})


def ended(row, day):
    return replace(row, status="canceled", plan_id="starter", state_at=at(day))


async def apply(event, current=None, plans=PLANS, **options):
    """``(the outcome, the row afterwards)``. A tuple of events is applied in the order given."""
    store = InMemorySubscriptionStore({current.tenant_id: current} if current else None)
    for one in event if isinstance(event, tuple) else (event,):
        outcome = await apply_billing_event(one, subscriptions=store, plans=plans,
                                            default_plan_id="starter", **options)
    return outcome, await store.get("acme")


@pytest.mark.asyncio
async def test_a_checkout_activates_the_plan_with_the_catalogs_limits():
    outcome, row = await apply(BillingEvent(
        EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_1",
        stripe_subscription_id="sub_1", plan_id="gold", expires_at="2030-02-01T00:00:00+00:00"))
    assert outcome is APPLIED
    assert row == Subscription(
        "acme", "gold", name="Gold", status="active", monthly_token_limit=1_000, overage_price=0.5,
        price_brl=30.0, expires_at="2030-02-01T00:00:00+00:00", stripe_customer_id="cus_1",
        stripe_subscription_id="sub_1")


@pytest.mark.asyncio
async def test_what_was_charged_wins_over_the_catalogs_price():
    _, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="gold",
                                      amount_charged=24.9))
    assert row.price_brl == 24.9
    for kind in (EVENT_CHECKOUT_COMPLETED, EVENT_SUBSCRIPTION_UPDATED, EVENT_INVOICE_PAID):
        _, row = await apply(said(kind, tenant_id="acme", plan_id="gold", amount_charged=0.5), CURRENT)
        assert row.price_brl == 0.5                                 # a price under one is a price


@pytest.mark.asyncio
async def test_what_the_event_does_not_name_is_left_blank_on_a_new_row():
    _, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="gold"))
    assert row == Subscription("acme", "gold", name="Gold", status="active", monthly_token_limit=1_000,
                               overage_price=0.5, price_brl=30.0)


@pytest.mark.asyncio
async def test_a_blank_customer_id_is_never_looked_up():
    """Every customer who never paid has a blank one, and the event is not theirs."""
    class First(InMemorySubscriptionStore):
        async def get_by_customer(self, customer_id):
            return CURRENT

    outcome = await apply_billing_event(BillingEvent(EVENT_SUBSCRIPTION_DELETED), plans=PLANS,
                                        subscriptions=First(), default_plan_id="starter")
    assert outcome is BillingOutcome.UNKNOWN_CUSTOMER


@pytest.mark.asyncio
async def test_a_checkout_that_says_little_keeps_what_the_row_knew():
    _, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="gold",
                                      status="past_due"), CURRENT)
    assert (row.plan_id, row.status, row.expires_at) == ("gold", "past_due", CURRENT.expires_at)
    assert (row.stripe_customer_id, row.stripe_subscription_id) == ("cus_1", "sub_1")
    assert (row.name, row.monthly_token_limit, row.overage_price) == ("Gold", 1_000, 0.5)


@pytest.mark.asyncio
async def test_a_first_checkout_with_no_plan_lands_on_the_default():
    _, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme"))
    assert row.plan_id == "starter"


@pytest.mark.asyncio
async def test_an_update_finds_the_tenant_by_customer_and_changes_the_plan():
    outcome, row = await apply(BillingEvent(
        EVENT_SUBSCRIPTION_UPDATED, customer_id="cus_1", stripe_subscription_id="sub_1",
        plan_id="silver", cancel_at_period_end=True), CURRENT)
    assert outcome == APPLIED
    assert (row.plan_id, row.name, row.monthly_token_limit) == ("silver", "Silver, monthly", 500)
    assert row.price_brl == 10.0 and row.cancel_at_period_end is True


@pytest.mark.asyncio
async def test_a_grant_survives_an_update_and_ends_at_a_payment():
    update = BillingEvent(EVENT_SUBSCRIPTION_UPDATED, customer_id="cus_1", plan_id="silver",
                          stripe_subscription_id="sub_1")
    _, row = await apply(update, CURRENT)
    assert (row.granted_by, row.granted_at) == ("admin", "2029-01-01")
    checkout = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="silver")
    _, row = await apply(checkout, CURRENT)
    assert (row.granted_by, row.granted_at) == ("", "")


@pytest.mark.asyncio
async def test_an_update_naming_a_tenant_with_no_row_grants_nothing():
    _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 2, tenant_id="acme", plan_id="gold"))
    assert (row.plan_id, row.granted_by) == ("gold", "")
    assert (row.bought_at, row.terms_at, row.state_at) == ("", at(2), at(2))    # nobody bought it


@pytest.mark.asyncio
async def test_a_paid_invoice_extends_the_period_and_ends_the_cancellation():
    lapsed = Subscription("acme", "gold", status="past_due", price_brl=30.0, expires_at="2030-01-01",
                          cancel_at_period_end=True, stripe_customer_id="cus_1")
    _, row = await apply(BillingEvent(EVENT_INVOICE_PAID, customer_id="cus_1",
                                      expires_at="2030-02-01", amount_charged=28.0), lapsed)
    assert (row.status, row.expires_at, row.cancel_at_period_end) == ("active", "2030-02-01", False)
    assert row.price_brl == 28.0


@pytest.mark.asyncio
async def test_an_invoice_that_carries_nothing_erases_nothing():
    outcome, row = await apply(said(EVENT_INVOICE_PAID), CURRENT)
    assert outcome == APPLIED
    assert (row.price_brl, row.expires_at) == (30.0, CURRENT.expires_at)


@pytest.mark.asyncio
async def test_a_failed_payment_and_a_deletion():
    _, row = await apply(said(EVENT_PAYMENT_FAILED), CURRENT)
    assert (row.status, row.plan_id) == ("past_due", "gold")
    _, row = await apply(said(EVENT_SUBSCRIPTION_DELETED), CURRENT)
    assert (row.status, row.plan_id, row.cancel_at_period_end) == ("canceled", "starter", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("event,said_back", [
    (BillingEvent(EVENT_IGNORED, tenant_id="acme"), BillingOutcome.IGNORED),
    (BillingEvent("something_new", tenant_id="acme"), BillingOutcome.IGNORED),
    (BillingEvent(EVENT_PAYMENT_FAILED, customer_id="cus_other"), BillingOutcome.UNKNOWN_CUSTOMER),
    (BillingEvent(EVENT_CHECKOUT_COMPLETED, plan_id="gold"), BillingOutcome.UNKNOWN_CUSTOMER)])
async def test_what_does_not_concern_a_known_subscription_changes_nothing(event, said_back):
    assert await apply(event, CURRENT) == (said_back, CURRENT)


def test_only_an_event_applied_whole_is_true():
    """``if outcome:`` must not hide a payment whose plan nobody knows."""
    assert [outcome for outcome in BillingOutcome if outcome] == [APPLIED]
    assert [outcome for outcome in BillingOutcome if outcome.ok] == [APPLIED]
    assert [outcome for outcome in BillingOutcome if outcome.written] == [APPLIED, UNKNOWN]
    assert {outcome.value for outcome in BillingOutcome} == {
        "applied", "unknown_plan", "unknown_purchase", "ignored", "unknown_customer", "other_subscription",
        "older_event", "subscription_ended"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED,
                                  EVENT_SUBSCRIPTION_DELETED])
async def test_a_status_event_never_creates_a_subscription(kind):
    outcome, row = await apply(BillingEvent(kind, tenant_id="acme"))
    assert outcome == BillingOutcome.UNKNOWN_CUSTOMER and row is None


# ── a plan nobody knows: the terms stay, and the caller is told ───────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["", "platinum"])
async def test_an_unknown_plan_keeps_the_terms_the_customer_has(named):
    update = said(EVENT_SUBSCRIPTION_UPDATED, plan_id=named, status="active", amount_charged=99.0)
    outcome, row = await apply(update, CURRENT)
    assert outcome is UNKNOWN and not outcome
    assert (row.plan_id, row.name, row.monthly_token_limit, row.overage_price) == (
        "gold", "Gold", 1_000, 0.5)
    assert row.price_brl == 99.0                                    # it was charged all the same
    _, row = await apply(replace(update, amount_charged=0.0), CURRENT)
    assert row.price_brl == 30.0


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [None, replace(CURRENT, status="canceled")])
async def test_with_no_terms_to_keep_an_unknown_plan_gets_the_defaults(current):
    """Never a silent zero: the budget gate reads a limit of zero as "no limit"."""
    outcome, row = await apply(BillingEvent(
        EVENT_CHECKOUT_COMPLETED, tenant_id="acme", stripe_subscription_id="sub_2",
        plan_id="platinum"), current)
    assert outcome == UNKNOWN
    assert (row.plan_id, row.name, row.monthly_token_limit, row.status) == (
        "starter", "Starter", 10, "active")
    assert evaluate_budget(BudgetInputs(subscription_status=row.status, monthly_tokens_used=10,
                                        monthly_token_limit=row.monthly_token_limit)).blocked


def terms(row):
    return row.plan_id, row.name, row.monthly_token_limit, row.overage_price


FREE = Subscription("acme", "starter", name="Starter", status="active", monthly_token_limit=25)
COURTESY = Subscription("acme", "gold", name="Gold", status="active", monthly_token_limit=1_000,
                        overage_price=0.5, expires_at="2029-06-01", granted_by="admin")
HAS_A_PLAN = {
    "paid": CURRENT, "expired": replace(CURRENT, expires_at="2029-06-01"),
    "owing": replace(CURRENT, status="past_due"), "not started": replace(CURRENT, status="inactive"),
    "courtesy that ended": COURTESY,
    "courtesy on the default plan": replace(COURTESY, plan_id="starter", monthly_token_limit=9_000)}


@pytest.mark.asyncio
@pytest.mark.parametrize("has", HAS_A_PLAN)
@pytest.mark.parametrize("bought", ["sub_2", ""])
@pytest.mark.parametrize("sold", [
    {"plan_id": "starter", "price_known": False}, {"plan_id": "silver", "price_known": False},
    {"plan_id": "", "price_known": False}, {"plan_id": "platinum"}], ids=[
        "stand-in", "better stand-in", "no stand-in", "not in the catalog"])
async def test_a_purchase_nobody_can_name_is_not_written_over_a_plan(has, bought, sold):
    """It did not pay for that plan: neither its id nor its date may go under it, whatever the state
    the plan is in. One that does not say which subscription it is may be a new one."""
    row = HAS_A_PLAN[has]
    purchase = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_2",
                            stripe_subscription_id=bought, amount_charged=1.0, occurred_at=at(9),
                            expires_at="2031-01-01", **sold)
    outcome, after = await apply(purchase, row)
    assert outcome is UNSOLD and after == row
    assert not outcome.written and not outcome.ok
    assert await apply(purchase, row, accept_out_of_order=True) == (UNSOLD, row)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED,
                                  EVENT_SUBSCRIPTION_UPDATED, EVENT_SUBSCRIPTION_DELETED])
@pytest.mark.parametrize("about", ["sub_1", ""])
@pytest.mark.parametrize("given", [{}, {"granted_by": "", "status": "inactive"}], ids=["courtesy", "not started"])
async def test_a_plan_nobody_sold_follows_no_event_but_a_purchase(kind, about, given):
    """The provider may know the customer from before. What another subscription of theirs does neither
    ends such a plan nor pays for more of it."""
    row = replace(COURTESY, stripe_customer_id="cus_1", **given)
    event = said(kind, 9, stripe_subscription_id=about, plan_id="gold", status="active",
                 expires_at="2031-01-01")
    assert await apply(event, row) == (BillingOutcome.OTHER_SUBSCRIPTION, row)
    outcome, after = await apply(replace(BOUGHT, plan_id="silver"), row)
    assert outcome is APPLIED and (after.plan_id, after.granted_by) == ("silver", "")


@pytest.mark.asyncio
async def test_an_update_is_not_a_purchase():
    """A row from a store that kept no subscription id: its customer's update says what it can."""
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 5, price_known=False, status="past_due"),
                               NAMELESS)
    assert outcome is UNKNOWN and (row.plan_id, row.status) == ("gold", "past_due")


@pytest.mark.asyncio
async def test_the_real_subscription_is_still_followed_after_such_a_purchase():
    """The renewal, the end, and only then a place on the row for what was bought meanwhile."""
    odd = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_1", plan_id="starter",
                       stripe_subscription_id="sub_2", price_known=False, occurred_at=at(5))
    renewal = said(EVENT_INVOICE_PAID, 7, expires_at="2030-03-01")
    outcome, row = await apply((odd, renewal), ROW)
    assert outcome is APPLIED and (row.stripe_subscription_id, row.expires_at) == ("sub_1", "2030-03-01")
    assert await apply(said(EVENT_SUBSCRIPTION_DELETED, 8, stripe_subscription_id="sub_2"), row) == (
        BillingOutcome.OTHER_SUBSCRIPTION, row)
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_DELETED, 9), row)
    assert outcome is APPLIED and (row.status, row.plan_id) == ("canceled", "starter")
    outcome, row = await apply(odd, row)
    assert outcome is UNKNOWN and (row.plan_id, row.stripe_subscription_id) == ("starter", "sub_2")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "past_due", "inactive"])
@pytest.mark.parametrize("stand_in", ["starter", "silver", "platinum", ""])
async def test_the_stored_subscriptions_own_checkout_keeps_its_plan(status, stand_in):
    """Told again when its price cannot be read: it is the payment of the plan on the row."""
    checkout = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id=stand_in,
                            stripe_subscription_id="sub_1", price_known=False, amount_charged=7.0,
                            expires_at="2030-03-01")
    outcome, row = await apply(checkout, replace(CURRENT, status=status))
    assert outcome is UNKNOWN and terms(row) == ("gold", "Gold", 1_000, 0.5)
    assert (row.status, row.stripe_subscription_id, row.expires_at, row.price_brl) == (
        "active", "sub_1", "2030-03-01", 7.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [None, FREE, replace(CURRENT, status="canceled")])
async def test_the_stand_in_is_the_plan_of_a_customer_who_has_none(current):
    outcome, row = await apply(BillingEvent(
        EVENT_CHECKOUT_COMPLETED, tenant_id="acme", stripe_subscription_id="sub_2",
        plan_id="silver", price_known=False), current)
    assert outcome is UNKNOWN and terms(row) == ("silver", "Silver, monthly", 500, 0.7)


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["starter", "platinum", ""])
async def test_a_default_plan_with_limits_of_its_own_keeps_them(named):
    """25 is not the catalog's number: somebody chose it for this customer."""
    outcome, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme",
                                            plan_id=named, price_known=False), FREE)
    assert outcome is UNKNOWN and terms(row) == ("starter", "Starter", 25, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["past_due", "canceled"])
async def test_an_unknown_price_does_not_hide_that_the_customer_stopped_paying(status):
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 5, status=status,
                                    price_known=False), ROW)
    assert outcome is UNKNOWN and row.status == status and row.plan_id == "gold"


@pytest.mark.asyncio
async def test_the_right_plan_replaces_the_stand_in_when_the_event_is_told_again():
    """The delivery that could not read the price, then the same one once it can."""
    unread = replace(BOUGHT, plan_id="starter", price_known=False, expires_at="")
    outcome, row = await apply((unread, BOUGHT))
    assert outcome is APPLIED and row == ROW
    # and it was bought when it was bought, not when an earlier subscription was
    again = {"stripe_subscription_id": "sub_2", "occurred_at": at(6)}
    outcome, row = await apply((replace(unread, **again), replace(BOUGHT, **again)), ended(ROW, 3))
    assert outcome is APPLIED and (row.bought_at, row.terms_at, row.state_at) == (at(6),) * 3


@pytest.mark.asyncio
async def test_a_purchase_nobody_can_name_does_not_make_an_earlier_one_old_news():
    """The customer bought gold, then something unmapped, and gold's checkout is delivered last."""
    odd = replace(BOUGHT, stripe_subscription_id="sub_2", plan_id="starter", price_known=False,
                  occurred_at=at(2))
    outcome, row = await apply(odd)
    assert outcome is UNKNOWN
    assert (row.bought_at, row.terms_at, row.state_at) == ("", "", at(2))
    outcome, row = await apply(BOUGHT, row)
    assert outcome is APPLIED and row == ROW


@pytest.mark.asyncio
async def test_a_subscription_that_ended_does_not_come_back_over_such_a_purchase():
    """Its id is no longer on the row, so the time of its own purchase is what still refuses it."""
    odd = replace(BOUGHT, stripe_subscription_id="sub_2", plan_id="silver", price_known=False,
                  occurred_at=at(5))
    _, row = await apply(odd, ended(ROW, 3))
    assert (row.plan_id, row.stripe_subscription_id, row.bought_at) == ("silver", "sub_2", at(1))
    assert await apply(BOUGHT, row) == (BillingOutcome.OLDER_EVENT, row)


@pytest.mark.asyncio
async def test_an_update_nobody_can_name_does_not_say_which_plan_it_is():
    """So a named one from just before it, delivered after it, still brings its plan."""
    odd = said(EVENT_SUBSCRIPTION_UPDATED, 5, status="active", price_known=False)
    named = said(EVENT_SUBSCRIPTION_UPDATED, 4, status="active", plan_id="silver")
    outcome, row = await apply((odd, named), ROW)
    assert outcome is APPLIED and (row.plan_id, row.terms_at, row.state_at) == ("silver", at(4), at(5))
    outcome, after = await apply(replace(odd, occurred_at=at(4)), replace(row, terms_at=at(3)))
    assert outcome is UNKNOWN and after == replace(row, terms_at=at(3))


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="platinum"),
    BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="gold", price_known=False),
    BillingEvent(EVENT_SUBSCRIPTION_UPDATED, tenant_id="acme")], ids=["name", "price", "blank"])
async def test_a_limit_is_never_made_up(event):
    """A limit of zero is "no limit". With no catalog, no terms and no default there is no number to
    write, so nothing is written and the caller hears it."""
    store = InMemorySubscriptionStore()
    with pytest.raises(ValueError, match=r"^the catalog has no plan 'starter' \(default_plan_id\), and "
                       "there are no other limits for a customer whose plan is unknown$"):
        await apply_billing_event(event, subscriptions=store, plans={}, default_plan_id="starter")
    assert await store.get("acme") is None


@pytest.mark.asyncio
async def test_a_catalog_without_the_default_still_serves_who_does_not_need_it():
    gold = {"gold": PLANS["gold"]}
    assert (await apply(BOUGHT, plans=gold))[0] is APPLIED
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 5, plan_id="silver"), ROW, plans=gold)
    assert outcome is UNKNOWN and terms(row) == terms(ROW)


@pytest.mark.asyncio
async def test_the_unsafe_option_records_an_unknown_plan_with_no_limits():
    outcome, row = await apply(
        BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="platinum"),
        CURRENT, zero_limits_for_unknown_plan=True)
    assert (row.plan_id, row.name) == ("platinum", "Platinum")
    assert (row.monthly_token_limit, row.overage_price, row.price_brl) == (0, 0.0, 0.0)
    assert outcome == UNKNOWN                                       # and it is told all the same
    outcome, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", plan_id="silver",
                                            price_known=False), CURRENT, zero_limits_for_unknown_plan=True)
    assert outcome == UNKNOWN and row.plan_id == "silver"           # the stand-in, over a paid plan
    _, row = await apply(BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme"),
                         zero_limits_for_unknown_plan=True)
    assert row.plan_id == "starter"
    _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED), CURRENT, zero_limits_for_unknown_plan=True)
    assert (row.plan_id, row.name, row.monthly_token_limit) == ("gold", "", 0)


# ── events arrive late, twice, and about other subscriptions ──────────────────────────────

BOUGHT = BillingEvent(EVENT_CHECKOUT_COMPLETED, tenant_id="acme", customer_id="cus_1",
                      stripe_subscription_id="sub_1", plan_id="gold",
                      expires_at="2030-02-01T00:00:00+00:00", occurred_at=at(1))
ROW = Subscription("acme", "gold", name="Gold", status="active", monthly_token_limit=1_000,
                   overage_price=0.5, price_brl=30.0, expires_at="2030-02-01T00:00:00+00:00",
                   stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
                   bought_at=at(1), terms_at=at(1), state_at=at(1))


@pytest.mark.asyncio
async def test_the_row_remembers_when_its_facts_happened():
    _, row = await apply(BOUGHT)
    assert row == ROW
    _, row = await apply(said(EVENT_PAYMENT_FAILED, 5), ROW)
    assert (row.bought_at, row.terms_at, row.state_at) == (at(1), at(1), at(5))
    _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 6, plan_id="silver"), row)
    assert (row.bought_at, row.terms_at, row.state_at) == (at(1), at(6), at(6))
    _, row = await apply(said(EVENT_INVOICE_PAID, None), row)       # an event with no time
    assert (row.status, row.state_at) == ("active", at(6))
    _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, None, plan_id="gold"), row)
    assert (row.bought_at, row.terms_at, row.state_at) == (at(1), at(6), at(6))


@pytest.mark.asyncio
async def test_a_row_with_no_time_takes_the_event_that_has_one():
    """A row the caller wrote, or a store from before the columns existed."""
    outcome, row = await apply(said(EVENT_PAYMENT_FAILED, 5), CURRENT)
    assert outcome is APPLIED and (row.status, row.state_at) == ("past_due", at(5))


NAMELESS = replace(ROW, stripe_subscription_id="")


@pytest.mark.asyncio
async def test_a_row_that_names_no_subscription_follows_its_customer():
    """The order still holds there, the end of a subscription included, and so does the end."""
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 5, plan_id="silver"), NAMELESS)
    assert outcome is APPLIED and (row.plan_id, row.stripe_subscription_id) == ("silver", "sub_1")
    paid = replace(NAMELESS, state_at=at(9))
    assert await apply(said(EVENT_SUBSCRIPTION_DELETED, 5), paid) == (BillingOutcome.OLDER_EVENT, paid)
    over = ended(NAMELESS, 3)
    invoice = said(EVENT_INVOICE_PAID, 9, stripe_subscription_id="")
    assert await apply(invoice, over) == (BillingOutcome.SUBSCRIPTION_ENDED, over)


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["sub_other", ""])
@pytest.mark.parametrize("kind", [EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED,
                                  EVENT_SUBSCRIPTION_UPDATED, EVENT_SUBSCRIPTION_DELETED])
@pytest.mark.parametrize("status", ["active", "past_due", "canceled"])
async def test_another_subscriptions_event_neither_cancels_nor_reactivates(kind, other, status):
    row = replace(ROW, status=status)
    event = said(kind, 9, stripe_subscription_id=other, plan_id="silver", status="active")
    assert await apply(event, row) == (BillingOutcome.OTHER_SUBSCRIPTION, row)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [EVENT_INVOICE_PAID, EVENT_PAYMENT_FAILED,
                                  EVENT_SUBSCRIPTION_UPDATED, EVENT_CHECKOUT_COMPLETED])
@pytest.mark.parametrize("day", [1, 3, 9, None])
async def test_a_canceled_subscription_does_not_come_back(kind, day):
    """Whatever the time says, and on a store that kept no time at all."""
    for row in (ended(ROW, 3), replace(ended(ROW, 3), bought_at="", terms_at="", state_at="")):
        event = said(kind, day, plan_id="gold", status="active")
        assert await apply(event, row) == (BillingOutcome.SUBSCRIPTION_ENDED, row)


@pytest.mark.asyncio
async def test_a_new_purchase_brings_the_customer_back():
    """Also when the end of the old subscription is the newer of the two events."""
    again = replace(BOUGHT, stripe_subscription_id="sub_2", occurred_at=at(3), expires_at="")
    for day in (2, 4):
        outcome, row = await apply(again, ended(ROW, day))
        assert outcome == APPLIED
        assert (row.status, row.plan_id, row.stripe_subscription_id) == ("active", "gold", "sub_2")
        assert (row.bought_at, row.terms_at, row.state_at) == (at(3),) * 3
        assert row.expires_at == ""             # not the end of the subscription that is over
    _, row = await apply(said(EVENT_SUBSCRIPTION_DELETED, 5), row)
    assert row.status == "active"               # the old one's end arriving last ends nothing


@pytest.mark.asyncio
async def test_a_purchase_from_an_adapter_that_names_no_subscription_still_counts():
    unnamed = replace(BOUGHT, stripe_subscription_id="", occurred_at=at(4))
    outcome, row = await apply(unnamed, ended(ROW, 3))
    assert outcome == APPLIED and (row.status, row.plan_id) == ("active", "gold")


@pytest.mark.asyncio
@pytest.mark.parametrize("day", [1, 2])
async def test_an_old_checkout_does_not_replace_a_newer_purchase(day):
    newer = replace(ROW, plan_id="silver", stripe_subscription_id="sub_2", bought_at=at(day))
    assert await apply(BOUGHT, newer) == (BillingOutcome.OLDER_EVENT, newer)


@pytest.mark.asyncio
async def test_a_new_customer_id_is_the_one_the_next_events_are_found_by():
    """A checkout opened without the customer's id makes the provider create another customer."""
    again = replace(BOUGHT, customer_id="cus_2", stripe_subscription_id="sub_2", occurred_at=at(5))
    renewal = BillingEvent(EVENT_INVOICE_PAID, customer_id="cus_2", stripe_subscription_id="sub_2",
                           occurred_at=at(8), expires_at="2030-04-01")
    for before in (ended(ROW, 3), replace(ROW, status="past_due"), FREE):
        outcome, row = await apply((again, renewal), before)
        assert outcome is APPLIED
        assert (row.stripe_customer_id, row.stripe_subscription_id, row.expires_at) == (
            "cus_2", "sub_2", "2030-04-01")
        assert await apply(said(EVENT_SUBSCRIPTION_DELETED, 9), row) == (
            BillingOutcome.UNKNOWN_CUSTOMER, row)


@pytest.mark.asyncio
async def test_facts_read_back_are_as_of_when_they_were_read():
    """A checkout delivered late carries what its subscription is NOW, so an event from between the two
    is old news; the purchase itself is still as old as it was."""
    read_late = replace(BOUGHT, plan_id="silver", read_at=at(6))
    _, row = await apply(read_late)
    assert (row.plan_id, row.bought_at, row.terms_at, row.state_at) == ("silver", at(1), at(6), at(6))
    between = said(EVENT_SUBSCRIPTION_UPDATED, 4, plan_id="gold", status="active")
    assert await apply(between, row) == (BillingOutcome.OLDER_EVENT, row)
    # told again later still, it is news about the subscription and not another purchase
    owing = replace(ROW, status="past_due", terms_at=at(3), state_at=at(3))
    outcome, row = await apply(read_late, owing)
    assert outcome is APPLIED and (row.status, row.bought_at, row.state_at) == ("active", at(1), at(6))


@pytest.mark.asyncio
async def test_a_checkout_told_again_later_does_not_move_the_purchase():
    """A slip says so twice, the second time when it is paid. A subscription bought between the two is
    the newer one, however late its own checkout arrives."""
    outcome, row = await apply((BOUGHT, replace(BOUGHT, occurred_at=at(5))))
    assert outcome is APPLIED and (row.bought_at, row.state_at) == (at(1), at(5))
    between = replace(BOUGHT, plan_id="silver", stripe_subscription_id="sub_2", occurred_at=at(3))
    outcome, row = await apply(between, row)
    assert outcome is APPLIED
    assert (row.plan_id, row.stripe_subscription_id, row.bought_at) == ("silver", "sub_2", at(3))


@pytest.mark.asyncio
@pytest.mark.parametrize("late,state", [
    ((EVENT_PAYMENT_FAILED, {}), "active"), ((EVENT_INVOICE_PAID, {}), "past_due"),
    ((EVENT_SUBSCRIPTION_UPDATED, {"status": "active", "plan_id": "silver"}), "past_due"),
    ((EVENT_CHECKOUT_COMPLETED, {"plan_id": "silver"}), "past_due")])
async def test_an_older_event_does_not_overwrite_a_newer_state(late, state):
    row = replace(ROW, status=state, terms_at=at(5), state_at=at(5))
    kind, fields = late
    assert await apply(said(kind, 4, **fields), row) == (BillingOutcome.OLDER_EVENT, row)
    outcome, _ = await apply(said(kind, 5, **fields), row)          # the same second is not older
    assert outcome == APPLIED


@pytest.mark.asyncio
async def test_the_time_is_compared_as_time_and_not_as_text():
    row = replace(ROW, state_at="2030-01-05T10:00:00+00:00", terms_at="2030-01-05T10:00:00+00:00")
    newer = replace(said(EVENT_PAYMENT_FAILED), occurred_at="2030-01-05T09:00:00-03:00")
    older = replace(said(EVENT_PAYMENT_FAILED), occurred_at="2030-01-05T12:00:00+03:00")
    assert (await apply(newer, row))[0] == APPLIED
    assert (await apply(older, row))[0] == BillingOutcome.OLDER_EVENT


@pytest.mark.asyncio
async def test_a_plan_change_is_not_lost_when_its_invoice_arrives_first():
    """One action, two events: dropping the older whole would lose the plan for good."""
    change = said(EVENT_SUBSCRIPTION_UPDATED, 4, plan_id="silver", status="past_due",
                  expires_at="2030-01-20", amount_charged=10.0)
    invoice = said(EVENT_INVOICE_PAID, 5, expires_at="2030-03-01", amount_charged=4.0)
    outcome, row = await apply((invoice, change), ROW)
    assert outcome == APPLIED
    assert (row.plan_id, row.name, row.monthly_token_limit, row.overage_price) == (
        "silver", "Silver, monthly", 500, 0.7)
    assert (row.status, row.expires_at, row.price_brl) == ("active", "2030-03-01", 4.0)
    assert (row.terms_at, row.state_at) == (at(4), at(5))
    # and an even older one does not undo it
    older = said(EVENT_SUBSCRIPTION_UPDATED, 3, plan_id="gold")
    assert await apply(older, row) == (BillingOutcome.OLDER_EVENT, row)


@pytest.mark.asyncio
async def test_the_end_of_the_stored_subscription_counts_however_late_it_is():
    paid = replace(ROW, state_at=at(9))
    outcome, row = await apply(said(EVENT_SUBSCRIPTION_DELETED, 5), paid)
    assert outcome == APPLIED and (row.status, row.state_at) == ("canceled", at(9))


@pytest.mark.asyncio
async def test_an_update_writes_its_status_and_a_silent_one_keeps_the_stored():
    owing = replace(ROW, status="past_due")
    for said_status, stored in (("active", "active"), ("canceled", "canceled"), ("", "past_due")):
        _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 5, plan_id="gold",
                                  status=said_status), owing)
        assert row.status == stored


@pytest.mark.asyncio
async def test_the_unsafe_option_applies_whatever_arrives():
    """What it costs, written down: each of these is a wrong row."""
    canceled = ended(ROW, 3)
    late = said(EVENT_INVOICE_PAID, 2)
    outcome, row = await apply(late, canceled, accept_out_of_order=True)
    assert outcome == APPLIED and row.status == "active"            # reactivated
    other = said(EVENT_SUBSCRIPTION_DELETED, 2, stripe_subscription_id="sub_old")
    _, row = await apply(other, ROW, accept_out_of_order=True)
    assert row.status == "canceled"                                 # the wrong one canceled
    silent = said(EVENT_SUBSCRIPTION_UPDATED, 2, plan_id="gold")
    _, row = await apply(silent, replace(ROW, status="past_due"), accept_out_of_order=True)
    assert (row.status, row.bought_at, row.state_at) == ("active", "", "")
    _, row = await apply(BOUGHT, ROW, accept_out_of_order=True)
    assert (row.bought_at, row.terms_at, row.state_at) == ("", "", "")      # nothing left to compare


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["false", "true", 1, None])
async def test_only_the_literal_true_arms_an_unsafe_option(word):
    options = {"accept_out_of_order": word, "zero_limits_for_unknown_plan": word}
    canceled = ended(ROW, 3)
    assert await apply(said(EVENT_INVOICE_PAID, 9), canceled, **options) == (
        BillingOutcome.SUBSCRIPTION_ENDED, canceled)
    _, row = await apply(said(EVENT_SUBSCRIPTION_UPDATED, 9, plan_id="platinum"), ROW, **options)
    assert terms(row) == terms(ROW)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["plans", "default_plan_id", "subscriptions"])
async def test_the_catalog_and_the_default_plan_must_be_given(missing):
    given = {"plans": PLANS, "default_plan_id": "starter", "subscriptions": InMemorySubscriptionStore()}
    del given[missing]
    with pytest.raises(TypeError, match=missing):
        await apply_billing_event(BillingEvent(EVENT_IGNORED), **given)
