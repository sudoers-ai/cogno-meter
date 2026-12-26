"""Which plan a customer is on, and whether it is live — asked once, answered the same everywhere."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cogno_meter import (
    BudgetInputs,
    InMemorySubscriptionStore,
    Subscription,
    SubscriptionStore,
    effective_status,
    evaluate_budget,
    live_plan_id,
    subscription_active,
    subscription_expired,
)

NOW = datetime(2030, 5, 10, 12, 0, tzinfo=timezone.utc)
PAST = "2030-05-10T11:59:59+00:00"
FUTURE = "2030-05-10T12:00:01+00:00"


def clock() -> datetime:
    return NOW


def sub(status="active", expires_at=FUTURE, plan_id="gold", **kw):
    return Subscription(tenant_id="acme", plan_id=plan_id, status=status, expires_at=expires_at, **kw)


# ── validity is the status AND the date ───────────────────────────────────────────────────

@pytest.mark.parametrize("status,expires_at,active", [
    ("active", FUTURE, True),
    ("active", PAST, False),            # only a provider event changes the column; time does not
    ("active", "", True),               # no end date is not "expired"
    ("active", "not a date", True),     # a malformed column never locks a paying customer out
    ("past_due", FUTURE, False),
    ("canceled", "", False),
    ("inactive", FUTURE, False),
], ids=["live", "lapsed", "no-end-date", "malformed-date", "past-due", "canceled", "inactive"])
def test_active_is_the_status_and_the_date(status, expires_at, active):
    assert subscription_active(sub(status, expires_at), now=clock) is active


@pytest.mark.parametrize("expires_at,expired", [
    (PAST, True), (FUTURE, False), ("", False), (None, False), ("not a date", False),
    ("2030-05-10T11:59:59Z", True), ("2030-05-10T12:00:01Z", False),
    ("2030-05-10T11:59:59", True), ("2030-05-10T12:00:01", False),       # no offset → UTC
    ("2030-05-10T13:59:59+02:00", True), ("2030-05-10T14:00:01+02:00", False),
    (NOW.isoformat(), False)])                                          # the last instant is paid
def test_expiry_reads_every_shape_of_the_date(expires_at, expired):
    assert subscription_expired(sub(expires_at=expires_at), now=clock) is expired


def test_nobody_is_neither_expired_nor_active():
    assert subscription_expired(None) is False
    assert subscription_active(None) is False


def test_without_an_injected_clock_the_real_one_decides():
    real = datetime.now(timezone.utc)
    assert subscription_active(sub(expires_at=(real + timedelta(days=30)).isoformat()))
    assert not subscription_active(sub(expires_at=(real - timedelta(days=30)).isoformat()))
    assert effective_status(sub(expires_at=(real - timedelta(days=30)).isoformat())) == "expired"
    assert live_plan_id(sub(expires_at=(real - timedelta(days=30)).isoformat()),
                        default_plan_id="starter") == "starter"


# ── the plan that follows from it ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("row,plan", [
    (sub(), "gold"), (sub(expires_at=PAST), "starter"), (sub(status="past_due"), "starter"),
    (None, "starter")])
def test_only_a_live_subscription_gives_its_own_plan(row, plan):
    assert live_plan_id(row, default_plan_id="starter", now=clock) == plan


def test_the_default_plan_must_be_named():
    with pytest.raises(TypeError):
        live_plan_id(sub())  # type: ignore[call-arg]


# ── what a person is shown ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row,shown", [
    (sub(), "active"), (sub(expires_at=PAST), "expired"),
    (sub(status="past_due", expires_at=PAST), "past_due"),       # its own word says more
    (sub(status="canceled", expires_at=PAST), "canceled"),
    (sub(status=""), ""), (None, "")])
def test_the_shown_status_only_rewrites_active(row, shown):
    assert effective_status(row, now=clock) == shown


# ── the row and the in-memory store ───────────────────────────────────────────────────────

def test_a_row_must_say_its_plan_and_starts_inactive():
    with pytest.raises(TypeError):
        Subscription("acme")  # type: ignore[call-arg]
    row = Subscription("acme", "starter")
    assert row.status == "inactive" and row.name == "" and row.price_brl == 0.0


def gate(row, used=260_000_000):
    """The monthly quota of a turn, asked of the allowance on the row and of nothing else."""
    return evaluate_budget(BudgetInputs(subscription_status=row.status, overage_price=row.overage_price,
                                        monthly_token_limit=row.monthly_token_limit,
                                        monthly_tokens_used=used))


def test_a_row_that_states_no_allowance_is_not_an_unlimited_one():
    """260 million tokens on a row that says only which plan it is. A 0 there would mean "no quota"."""
    row = sub()
    assert row.monthly_token_limit is None
    with pytest.raises(ValueError, match="monthly_token_limit"):
        gate(row)
    assert not gate(sub(monthly_token_limit=0)).blocked                          # stated: no quota
    assert gate(sub(monthly_token_limit=600_000)).blocked


@pytest.mark.asyncio
async def test_the_store_keeps_one_row_per_tenant_and_finds_it_by_customer():
    store = InMemorySubscriptionStore({"beta": sub(stripe_customer_id="")})
    assert isinstance(store, SubscriptionStore)
    await store.put(sub(plan_id="silver", stripe_customer_id="cus_1"))
    await store.put(sub(plan_id="gold", stripe_customer_id="cus_1"))
    found = await store.get("acme")
    assert found is not None and found.plan_id == "gold"
    assert await store.get_by_customer("cus_1") == found
    assert await store.get_by_customer("cus_2") is None
    assert await store.get("nobody") is None


@pytest.mark.asyncio
async def test_a_blank_customer_id_matches_nobody():
    """Every customer without a payment has a blank one; matching it would pick any of them."""
    store = InMemorySubscriptionStore({"beta": sub(stripe_customer_id="")})
    assert await store.get_by_customer("") is None
