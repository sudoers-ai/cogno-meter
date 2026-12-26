"""Overage: the arithmetic, the terms, and one charge per closed period whatever goes wrong."""

import asyncio
import decimal
import logging
import random
from collections import Counter
from types import SimpleNamespace

import pytest
from guard_catalogue import CATALOGUE, GROVE, SEED, Store, plan, subscription

from cogno_meter import PriceBook, compute_bill
from cogno_meter.guard import UnreadableValue
from cogno_meter.guard.overage import (ChargeRejected, ContractGone, OriginLedgerUnavailable, OverageBiller,
                                       OverageCharge, OverageOutcome, OverageStatus,
                                       OverageUnsettled, PeriodNotClosed, PeriodTerms,
                                       PeriodTermsUnavailable, default_description,
                                       discounted_overage_brl, estimate_overage_brl,
                                       is_idempotency_conflict, overage_key, overage_origin_split,
                                       overage_split_tokens, resolve_billing_terms)

NAN, INF = float("nan"), float("inf")
BOOK = PriceBook.default()


# ── the arithmetic ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("over, own, total, expected", [
    (3_000, 0, 5_000, (0, 3_000)), (3_000, 2_500, 5_000, (1_500, 1_500)),
    (700, 29, 100, (203, 497)),            # 700 x 0.29 is 202.99 in binary
    (10, 1, 3, (3, 7)), (1, 1, 1, (1, 0)),
    (3_000, 9_000, 5_000, (3_000, 0)), (3_000, -4, 5_000, (0, 3_000)),
    (3_000, 10, 0, (0, 3_000)), (3_000, 10, -1, (0, 3_000)), (0, 10, 10, (0, 0)),
    (-8, 10, 10, (0, 0))])
def test_the_split_is_whole_tokens_and_adds_up(over, own, total, expected):
    assert overage_split_tokens(overage_tokens=over, tenant_tokens=own,
                                total_tokens=total) == expected


@pytest.mark.parametrize("bad", [None, NAN, INF, True, "7", 1.5, 10**30],
                         ids=["none", "nan", "inf", "bool", "text", "fraction", "huge"])
@pytest.mark.parametrize("name", ["overage_tokens", "tenant_tokens", "total_tokens"])
def test_a_split_of_something_that_is_not_a_count_raises(name, bad):
    good = {"overage_tokens": 5, "tenant_tokens": 1, "total_tokens": 9}
    with pytest.raises(UnreadableValue, match=name):
        overage_split_tokens(**{**good, name: bad})


def price(over, own, total, rate, factor=0.4):
    return discounted_overage_brl(overage_tokens=over, tenant_tokens=own, total_tokens=total,
                                  rate=rate, own_key_factor=factor)


def test_the_price_discounts_only_the_own_key_part():
    assert price(2_000_000, 0, 10, 3.2) == 6.4
    assert price(2_000_000, 5, 10, 3.2) == 4.48          # half at 3.2, half at 1.28
    assert price(2_000_000, 10, 10, 3.2) == 2.56
    assert price(2_000_000, 10, 10, 3.2, factor=0.0) == 0.0
    assert price(2_000_000, 10, 10, 3.2, factor=1.0) == 6.4


def test_the_cent_is_rounded_half_up_once_over_the_whole():
    assert price(5_000, 0, 1, 1.0) == 0.01               # 0.005
    assert price(4_999, 0, 1, 1.0) == 0.0
    assert price(12_000, 1, 2, 1.0, factor=0.5) == 0.01  # 0.006 + 0.003
    assert price(1, 0, 1, 10_000.0) == 0.01


def test_nothing_over_or_no_price_costs_nothing():
    assert price(0, 0, 1, 3.2) == price(-9, 0, 1, 3.2) == price(9_000_000, 0, 1, 0.0) == 0.0


def test_the_process_decimal_context_does_not_change_an_invoice():
    with decimal.localcontext(decimal.Context(prec=3, rounding=decimal.ROUND_DOWN)):
        assert price(7_654_321, 0, 1, 3.21) == 24.57


@pytest.mark.parametrize("rate", [None, NAN, INF, -1.0, True, "3.2", 1e300],
                         ids=["none", "nan", "inf", "negative", "bool", "text", "huge"])
def test_a_rate_that_is_not_a_price_never_becomes_an_amount(rate):
    with pytest.raises(UnreadableValue, match="overage"):
        price(10**9, 0, 1, rate)


@pytest.mark.parametrize("factor", [None, NAN, -0.1, 1.1, True, "0.5"],
                         ids=["none", "nan", "negative", "above-one", "bool", "text"])
def test_a_discount_is_a_share(factor):
    with pytest.raises(UnreadableValue, match="own_key_factor"):
        price(5, 1, 2, 3.2, factor=factor)


def test_the_subscription_terms_win_and_only_none_is_not_stated():
    assert resolve_billing_terms(subscription(), GROVE) == (2_000_000, 3.2)
    own = subscription(monthly_token_limit=5_000, overage_price=1.7)
    assert resolve_billing_terms(own, GROVE) == (5_000, 1.7)
    zero = subscription(monthly_token_limit=0, overage_price=0.0)
    assert resolve_billing_terms(zero, GROVE) == (0, 0.0)
    assert resolve_billing_terms(zero, GROVE, zero_means_plan=True) == (2_000_000, 3.2)
    assert resolve_billing_terms(zero, GROVE, zero_means_plan=1) == (0, 0.0)
    assert resolve_billing_terms(own, GROVE, zero_means_plan=True) == (5_000, 1.7)


@pytest.mark.parametrize("change", [{"overage_price": NAN}, {"overage_price": "3"},
                                    {"overage_price": -2}, {"monthly_token_limit": -1},
                                    {"monthly_token_limit": True}],
                         ids=["nan", "text", "negative", "limit", "bool"])
def test_damaged_terms_raise(change):
    with pytest.raises(UnreadableValue):
        resolve_billing_terms(subscription(**change), GROVE)


def test_the_estimate_is_the_charge():
    sub = subscription()
    assert estimate_overage_brl(4_000_000, sub, plan=GROVE) == 6.4
    assert estimate_overage_brl(4_000_000, sub, plan=GROVE, tenant_tokens=1, total_tokens=2) == 4.48
    assert estimate_overage_brl(2_000_000, sub, plan=GROVE) == 0.0
    assert estimate_overage_brl(9_000_000, None, plan=GROVE) == 0.0
    cheap = subscription(monthly_token_limit=1, overage_price=0.5)
    assert estimate_overage_brl(4_000_001, cheap, plan=GROVE) == 2.0
    dear = subscription(monthly_token_limit=1_000, overage_price=10_000.0)
    assert estimate_overage_brl(1_000, dear, plan=GROVE) == 0.0
    assert estimate_overage_brl(9_000_000, subscription("seed"), plan=SEED) == 0.0
    none = subscription(monthly_token_limit=0)
    assert estimate_overage_brl(9_000_000, none, plan=GROVE) == 0.0
    assert estimate_overage_brl(4_000_000, none, plan=GROVE, zero_means_plan=True) == 6.4
    with pytest.raises(UnreadableValue, match="monthly_tokens"):
        estimate_overage_brl(None, sub, plan=GROVE)


# ── the split of usage by key ─────────────────────────────────────────────────────────────────


class Origins:
    def __init__(self, since_map, all_map):
        self.maps, self.calls = {True: since_map, False: all_map}, []

    async def origin_tokens(self, tenant_id, *, period=None, since=None):
        self.calls.append((tenant_id, period, since))
        return self.maps[since is not None]


async def split(source, **kw):
    args = {"period": "2031-04", "rollup_billable": 100, "since": 5.0, **kw}
    return await overage_origin_split(source, "acme", **args)


async def test_the_own_key_share_counts_from_its_start_over_everything():
    source = Origins({"tenant": 30, None: 9}, {"tenant": 40, "platform": 50, None: 10})
    assert await split(source) == (30, 100)
    assert source.calls == [("acme", "2031-04", 5.0), ("acme", "2031-04", None)]
    assert await split(Origins({}, {"platform": 100})) == (0, 100)
    assert await split(Origins({"own": 7}, {"own": 100}), own_key="own") == (7, 100)


@pytest.mark.parametrize("since_map, all_map", [
    (None, {}), ({}, None), ({"tenant": None}, {}), ({"tenant": 1}, {"tenant": None}),
    ({"tenant": NAN}, {}), ({"tenant": "4"}, {}), ({}, {"platform": -1}), ({}, {"platform": True})],
    ids=["no-own", "no-all", "own-none", "all-none", "nan", "text", "negative", "bool"])
async def test_a_split_that_cannot_be_read_is_not_a_split_of_zero(since_map, all_map):
    with pytest.raises(OriginLedgerUnavailable) as caught:
        await split(Origins(since_map, all_map))
    assert "acme" not in str(caught.value)


@pytest.mark.parametrize("empty", [{}, {"tenant": 0}, {None: 0, "platform": 0}],
                         ids=["no-rows", "zero", "zeros"])
async def test_an_empty_split_of_a_period_with_usage_is_not_the_full_price(empty):
    """Ten million tokens over at 3.20, all on the tenant's own key at half the price: 16.00 are owed,
    and an empty split would make them 32.00."""
    half = plan("grove", monthly_token_limit=2_000_000, overage_price=3.2, own_key_overage_factor=0.5)
    world = World(12_000_000)

    async def origin_tokens(tenant_id, *, period=None, since=None):
        return world.split
    world.origin_tokens, world.split = origin_tokens, empty
    with pytest.raises(OriginLedgerUnavailable) as caught:
        await biller(world, plan_of=lambda s: half).settle("acme")
    assert "acme" not in str(caught.value)
    for flag in (False, 1, "yes"):
        out = await biller(world, plan_of=lambda s: half,
                           empty_split_is_full_price=flag).bill_all(["acme"])
        assert (out["billed"], out["failed"]) == (0, 1)
    assert world.sent == [] and world.claimed == set()                     # still chargeable
    world.split = {"tenant": 12_000_000}
    assert await biller(world, plan_of=lambda s: half).bill_tenant("acme") == 16.0
    world.split = empty
    assert await biller(world, plan_of=lambda s: half, empty_split_is_full_price=True).bill_tenant(
        "globex") == 32.0


async def test_an_empty_split_of_a_period_nobody_used_is_an_answer():
    assert await split(Origins({}, {}), rollup_billable=0) == (0, 0)
    assert await split(Origins({}, {}), empty_split_is_full_price=True) == (0, 0)


async def test_two_ledgers_that_disagree_are_reported(caplog):
    with caplog.at_level(logging.INFO, logger="cogno_meter"):
        await split(Origins({"tenant": 3}, {"tenant": 100}))
        await split(Origins({"tenant": 100}, {"tenant": 100}))
        assert caplog.records == []
        await split(Origins({"tenant": 3}, {"tenant": 97}))
        await split(Origins({"tenant": 300}, {"tenant": 100}))
    drift, impossible = caplog.records
    assert drift.levelno == logging.INFO and "delta=-3 tenant_tokens=3" in drift.getMessage()
    assert impossible.levelno == logging.WARNING and "tenant_tokens=300" in impossible.getMessage()


# ── the biller ────────────────────────────────────────────────────────────────────────────────


class ProviderTimeout(Exception):
    pass


class IdempotencyError(Exception):
    pass


class World:
    """The deployment's store and the payment provider, in memory. ``script`` says what happens to
    each call to the provider; it remembers an idempotency key for ``key_ttl`` seconds."""

    def __init__(self, used=4_000_000, *, script=(), key_ttl=10**9, own=0.0):
        self.used, self.script, self.key_ttl, self.own = used, list(script), key_ttl, own
        self.now, self.claimed, self.items, self.keys = 0.0, set(), [], {}
        self.sent, self.audits, self.reads = [], [], []

    async def bill(self, tenant_id, plan, *, period):
        self.reads.append((tenant_id, period))
        used = self.used[tenant_id] if isinstance(self.used, dict) else self.used
        if isinstance(used, Exception):
            raise used
        return compute_bill(plan=plan, billable_tokens=used, provider_cost_usd=0.0, book=BOOK)

    async def origin_tokens(self, tenant_id, *, period=None, since=None):
        if self.own is None:
            return None
        return {"tenant": int(1_000 * self.own), None: 1_000 - int(1_000 * self.own)}

    async def claim_overage(self, tenant_id, period):
        await asyncio.sleep(0)
        if (tenant_id, period) in self.claimed:
            return False
        self.claimed.add((tenant_id, period))
        return True

    async def release_overage(self, tenant_id, period):
        self.claimed.discard((tenant_id, period))

    async def create_invoice_item(self, customer_id, *, amount, currency, description,
                                  idempotency_key=""):
        await asyncio.sleep(0)
        self.sent.append((customer_id, amount, currency, description, idempotency_key))
        what = self.script.pop(0) if self.script else "ok"
        if what == "rejected":
            raise ChargeRejected()
        if what == "never arrived":
            raise ProviderTimeout("customer acct-9")
        if what == "killed before":
            raise asyncio.CancelledError()
        known = self.keys.get(idempotency_key)
        if known is not None and self.now - known[0] < self.key_ttl:
            if known[1] != amount:
                raise IdempotencyError("acct-9")
            item = known[2]
        else:
            item = f"item-{len(self.items)}"
            self.items.append((idempotency_key, amount))
            self.keys[idempotency_key] = (self.now, amount, item)
        if what == "answer lost":
            raise ProviderTimeout("customer acct-9")
        if what == "killed after":
            raise asyncio.CancelledError()
        return item

    async def charge_of(self, tenant_id, period):
        """What the provider's own list of items says."""
        return next((f"item-{i}" for i, (key, _amount) in enumerate(self.items)
                     if key == overage_key(tenant_id, period)), None)

    async def audit(self, *row):
        self.audits.append(row)


def unchanged(store, plan_of=lambda s: CATALOGUE.get(s.plan_id)):
    """``terms_of`` for a tenant whose contract never changed."""
    async def terms_of(tenant_id, period):
        sub = await store.get(tenant_id)
        return None if sub is None else PeriodTerms.of(sub, plan_of(sub), period=period)
    return terms_of


def biller(world, sub=None, **kw):
    store = sub if hasattr(sub, "get") else Store(subscription() if sub is None else sub)
    args = dict(customer_of=lambda s: s.customer, closed_period=lambda: "2031-04", exempt=(),
                currency="eur", charge=True, audit=world.audit)
    if kw.get("claim_proves_charge") is not True:
        args["charge_of"] = world.charge_of
    if kw.get("charge_at_current_terms") is True:
        args["plan_of"] = lambda s: CATALOGUE.get(s.plan_id)
    elif "terms_of" not in kw:
        args["terms_of"] = unchanged(store, *([kw.pop("plan_of")] if "plan_of" in kw else []))
    args.update(kw)
    return OverageBiller(world, store, world, **args)


async def test_the_last_closed_period_is_charged_once():
    world = World(own=0.5)
    out = await biller(world).settle("acme")
    assert out == OverageOutcome("acme", "2031-04", OverageStatus.CHARGED, tokens=2_000_000,
                                 amount=4.48, item_id="item-0")
    assert world.sent == [("acct-9", 4.48, "eur", "Overage 2031-04: 2,000,000 tokens",
                           "overage:acme:2031-04")]
    assert world.audits == [("acme", "OVERAGE_BILLED", "item-0", {
        "period": "2031-04", "tokens": 2_000_000, "amount": 4.48, "tenant_tokens": 1_000_000,
        "full_tokens": 1_000_000, "fraction": 0.5})]
    again = await biller(world).settle("acme")
    assert again == OverageOutcome("acme", "2031-04", OverageStatus.ALREADY_BILLED, tokens=2_000_000,
                                   item_id="item-0")
    assert len(world.items) == 1 and await biller(world).bill_tenant("acme") == 0.0


# ── whose terms ───────────────────────────────────────────────────────────────────────────────


async def test_a_closed_period_is_charged_by_its_own_terms_and_not_by_todays():
    """Nine million tokens under an allowance of ten, and then a move to a plan of two: nothing is
    owed, and today's contract would charge seven million at 2.50."""
    today = subscription(monthly_token_limit=2_000_000, overage_price=2.5)

    async def terms_of(tenant_id, period):
        return {"2031-04": PeriodTerms("2031-04", 10_000_000, 2.5, 1.0)}.get(period)
    world = World(9_000_000)
    out = await biller(world, today, terms_of=terms_of).settle("acme")
    assert (out.status, out.amount) == (OverageStatus.WITHIN_ALLOWANCE, None)
    assert world.sent == [] and world.claimed == set()
    assert await biller(world, today, charge_at_current_terms=True).bill_tenant("acme") == 17.5


async def test_every_term_is_the_periods_the_price_and_the_discount_too():
    async def terms_of(tenant_id, period):
        return PeriodTerms(period, 1_000_000, 4.0, 0.25)
    world = World(3_000_000, own=1.0)                 # today: two million at 3.20, own key at 0.4
    assert await biller(world, terms_of=terms_of).bill_tenant("acme") == 2.0


async def test_terms_nobody_wrote_down_are_never_todays(caplog):
    async def unknown(tenant_id, period):
        return None

    async def another_month(tenant_id, period):
        return PeriodTerms("2031-05", 1, 9.0, 1.0)

    async def bare(tenant_id, period):
        return (2_000_000, 3.2)

    async def broken(tenant_id, period):
        raise ProviderTimeout("acct-9")
    for terms_of, error in ((unknown, "-"), (another_month, "-"), (bare, "-"),
                            (broken, "ProviderTimeout")):
        for charge in (True, False):
            caplog.clear()
            world = World()
            with pytest.raises(PeriodTermsUnavailable) as caught:
                await biller(world, terms_of=terms_of, charge=charge).settle("acme")
            assert f"event=overage_terms_unavailable tenant=acme period=2031-04 error={error}" \
                in caplog.text
            assert "acct-9" not in caplog.text + str(caught.value)
            assert world.sent == [] and world.claimed == set() and world.audits == []


async def test_a_run_names_the_tenants_whose_terms_are_unknown():
    async def terms_of(tenant_id, period):
        return None if tenant_id == "b" else PeriodTerms(period, 2_000_000, 3.2, 1.0)
    out = await biller(World(), terms_of=terms_of).bill_all(["a", "b", "c"])
    assert out == {"billed": 2, "failed": 1, "total": 12.8, "dry_run": False,
                   "terms_unavailable": ["b"]}


def test_a_biller_says_whose_terms_it_charges_by():
    world, plan_of, terms_of = World(), CATALOGUE.get, unchanged(Store(subscription()))
    args = dict(customer_of=len, closed_period=str, exempt=(), currency="eur")
    for wrong in ({}, {"plan_of": plan_of}, {"plan_of": plan_of, "charge_at_current_terms": 1},
                  {"charge_at_current_terms": True}, {"terms_of": terms_of, "plan_of": plan_of},
                  {"terms_of": terms_of, "zero_terms_mean_plan": True},
                  {"terms_of": terms_of, "plan_of": plan_of, "charge_at_current_terms": True}):
        with pytest.raises(TypeError, match="terms_of"):
            OverageBiller(world, None, world, **args, **wrong)


@pytest.mark.parametrize("wrong", [("2031-4", 1, 1.0, 1.0), ("2031-04", None, 1.0, 1.0),
                                   ("2031-04", 1, None, 1.0), ("2031-04", 1, NAN, 1.0),
                                   ("2031-04", -1, 1.0, 1.0), ("2031-04", 1, 1.0, None),
                                   ("2031-04", 1, 1.0, 1.1)],
                         ids=["period", "no-allowance", "no-price", "nan", "negative", "no-factor",
                              "factor"])
def test_the_terms_of_a_period_are_all_stated(wrong):
    with pytest.raises(ValueError):
        PeriodTerms(*wrong)


async def test_a_price_below_one_and_an_allowance_of_one_token_are_charged():
    small = subscription(monthly_token_limit=1, overage_price=0.5)
    assert await biller(World(1_000_001), small).bill_tenant("acme") == 0.5
    with pytest.raises(AttributeError):
        (await biller(World()).settle("acme")).amount = 0.0


@pytest.mark.parametrize("own, total, fraction, parts", [
    (1, 3, 0.333333, (666_666, 1_333_334)), (5, 3, 1.0, (2_000_000, 0)), (1, 1, 1.0, (2_000_000, 0)),
    (0, 0, 0.0, (0, 2_000_000))])
async def test_the_audit_says_how_the_amount_was_split(own, total, fraction, parts):
    world = World()

    async def origin_tokens(tenant_id, *, period=None, since=None):
        return {"tenant": own} if since is not None else {"platform": total}
    world.origin_tokens = origin_tokens
    await biller(world, own_key_since=5.0, empty_split_is_full_price=True).settle("acme")
    detail = world.audits[0][3]
    assert (detail["fraction"], detail["tenant_tokens"], detail["full_tokens"]) == (fraction, *parts)


async def test_two_ledgers_that_agree_are_not_reported(caplog):
    world = World(4_000_000)

    async def origin_tokens(tenant_id, *, period=None, since=None):
        return {"tenant": 0, "platform": 4_000_000}
    world.origin_tokens = origin_tokens
    with caplog.at_level(logging.INFO, logger="cogno_meter"):
        await biller(world).settle("acme")
    assert "event=overage_origin_reconcile" not in caplog.text


async def test_the_money_that_moved():
    assert await biller(World()).bill_tenant("acme", period="2031-02") == 6.4


@pytest.mark.parametrize("flag", [None, False, 1, "true"], ids=["omitted", "false", "one", "text"])
async def test_without_the_literal_true_nothing_is_charged_or_claimed(flag):
    world = World()
    kw = {} if flag is None else {"charge": flag}
    args = dict(terms_of=unchanged(Store(subscription())), customer_of=lambda s: "acct-9", exempt=(),
                currency="eur", closed_period=lambda: "2031-04", audit=world.audit, **kw)
    it = OverageBiller(world, Store(subscription()), world, **args)
    out = await it.settle("acme")
    assert (out.status, out.amount) == (OverageStatus.REHEARSED, 6.4)
    assert world.sent == [] and world.claimed == set()
    assert world.audits[0][1:3] == ("OVERAGE_DRY_RUN", "dry-run")
    assert await it.bill_tenant("acme") == 0.0
    assert (await it.settle("acme", period="2031-07")).status is OverageStatus.REHEARSED


@pytest.mark.parametrize("sub, used, status", [
    (subscription("seed"), 9_000_000, OverageStatus.NO_RATE),
    (subscription(overage_price=0.0), 9_000_000, OverageStatus.NO_RATE),
    (subscription(customer=""), 9_000_000, OverageStatus.NO_CUSTOMER),
    (subscription(customer=None), 9_000_000, OverageStatus.NO_CUSTOMER),
    (subscription(monthly_token_limit=0), 9_000_000, OverageStatus.NO_ALLOWANCE),
    (subscription(), 2_000_000, OverageStatus.WITHIN_ALLOWANCE),
    (subscription(), 2_000_100, OverageStatus.BELOW_ONE_CENT)],
    ids=["hard-stop", "agreed-zero", "no-customer", "customer-none", "no-allowance", "within", "cent"])
async def test_reasons_to_charge_nothing_leave_the_period_chargeable(sub, used, status):
    world = World(used)
    out = await biller(world, sub).settle("acme")
    assert (out.status, out.amount) == (status, None)
    assert out.tokens == (100 if status is OverageStatus.BELOW_ONE_CENT else 0)
    assert world.sent == [] and world.claimed == set() and world.audits == []


async def test_nobody_to_bill():
    assert (await biller(World(), Store(None)).settle("acme")).status is OverageStatus.NO_SUBSCRIPTION
    world = World()
    none = OverageBiller(world, None, world, terms_of=unchanged(Store(None)),
                         customer_of=lambda s: "x", closed_period=lambda: "2031-04", exempt=(),
                         currency="eur", charge=True, charge_of=world.charge_of)
    assert (await none.settle("acme")).status is OverageStatus.NO_SUBSCRIPTION


def after_the_contract(world, *, limit=2_000_000, price=2.5, **kw):
    """A biller whose tenants have no subscription any more, and terms written down for every month."""
    async def terms_of(tenant_id, period):
        return PeriodTerms(period, limit, price, 1.0)
    return biller(world, Store(None), **{"terms_of": terms_of, **kw})


@pytest.mark.parametrize("charge", [True, False], ids=["charging", "rehearsing"])
async def test_a_debt_does_not_vanish_with_its_contract(charge, caplog):
    """Nine million tokens under an allowance of two at 2.50, and then the subscription was deleted: 17.50
    that no run mentioned."""
    world = World(9_000_000)
    for _run in range(2):
        out = await after_the_contract(world, charge=charge).bill_all(["acme"])
        assert (out["billed"], out["failed"], out.get("unsettled")) == (0, 1, ["acme"])
    assert "event=overage_contract_gone tenant=acme period=2031-04 amount=17.50 error=-" in caplog.text
    assert world.sent == [] and world.claimed == set() and world.audits == []
    with pytest.raises(ContractGone) as caught:
        await after_the_contract(world, charge=charge).settle("acme")
    assert isinstance(caught.value, OverageUnsettled) and "acme" not in str(caught.value)
    assert (caught.value.tenant_id, caught.value.period) == ("acme", "2031-04")


async def test_a_period_charged_before_its_contract_was_deleted_is_not_owed(caplog):
    world = World(4_000_000)
    assert await biller(world).bill_tenant("acme") == 6.4
    again = await after_the_contract(world).settle("acme")
    assert (again.status, again.item_id) == (OverageStatus.ALREADY_BILLED, "item-0")
    assert "unsettled" not in await after_the_contract(world).bill_all(["acme"])
    assert "overage_contract_gone" not in caplog.text

    async def down(tenant_id, period):
        raise ProviderTimeout("acct-9")
    for kw, error in (({"charge_of": down}, "ProviderTimeout"), ({"claim_proves_charge": True}, "-")):
        caplog.clear()                                 # nobody can say it was charged: it is told
        assert (await after_the_contract(world, **kw).bill_all(["acme"]))["unsettled"] == ["acme"]
        assert f"amount=5.00 error={error}" in caplog.text and "acct-9" not in caplog.text
    assert len(world.items) == 1


@pytest.mark.parametrize("used, terms, status", [
    (2_000_000, {}, OverageStatus.WITHIN_ALLOWANCE), (2_000_100, {}, OverageStatus.BELOW_ONE_CENT),
    (9_000_000, {"price": 0.0}, OverageStatus.NO_RATE), (9_000_000, {"limit": 0}, OverageStatus.NO_ALLOWANCE)],
    ids=["within", "cent", "no-price", "no-quota"])
async def test_a_deleted_contract_that_owes_nothing_is_nobodys_business(used, terms, status):
    world = World(used)
    assert (await after_the_contract(world, **terms).settle("acme")).status is status
    assert "unsettled" not in await after_the_contract(world, **terms).bill_all(["acme"])


async def test_whether_a_deleted_contract_owes_is_not_guessed():
    async def down(tenant_id, period):
        raise ProviderTimeout("acct-9")
    world = World(9_000_000)
    out = await after_the_contract(world, terms_of=down).bill_all(["acme"])
    assert (out["failed"], out["terms_unavailable"]) == (1, ["acme"])
    now = biller(world, Store(None), charge_at_current_terms=True)          # there are none to ask
    assert (await now.settle("acme")).status is OverageStatus.NO_SUBSCRIPTION


async def test_an_exempt_tenant_is_never_read_or_claimed():
    world = World()
    out = await biller(world, exempt=["acme"]).settle("acme")
    assert (out.status, out.tokens) == (OverageStatus.EXEMPT, 0)
    assert world.reads == [] and world.claimed == set()


async def test_the_legacy_zero_is_an_option():
    legacy = subscription(monthly_token_limit=0, overage_price=0.0)
    now = {"charge_at_current_terms": True}
    out = await biller(World(), legacy, zero_terms_mean_plan=True, **now).settle("acme")
    assert (out.status, out.amount) == (OverageStatus.CHARGED, 6.4)
    assert (await biller(World(), legacy, zero_terms_mean_plan=1, **now).settle("acme")
            ).status is OverageStatus.NO_RATE
    written = PeriodTerms.of(legacy, GROVE, period="2031-04", zero_means_plan=True)
    assert written == PeriodTerms("2031-04", 2_000_000, 3.2, 0.4)


@pytest.mark.parametrize("tokens", [None, NAN, -1, True, "9"],
                         ids=["none", "nan", "negative", "bool", "text"])
async def test_an_overage_that_is_not_a_count_is_never_charged(tokens):
    world = World()

    async def bill(tenant_id, plan, *, period):
        return SimpleNamespace(overage_tokens=tokens)
    world.bill = bill
    with pytest.raises(UnreadableValue, match="overage_tokens"):
        await biller(world).settle("acme")
    assert world.sent == [] and world.claimed == set()


async def test_without_the_split_the_full_price_is_not_charged_in_silence(caplog):
    world = World(own=None)
    with pytest.raises(OriginLedgerUnavailable):
        await biller(world).settle("acme")
    assert world.sent == [] and world.claimed == set()
    assert "event=overage_origin_unavailable tenant=acme" in caplog.text


async def test_a_plan_with_one_price_needs_no_split():
    world = World(own=None)
    flat = plan("grove", monthly_token_limit=2_000_000, overage_price=3.2)
    assert await biller(world, plan_of=lambda s: flat).bill_tenant("acme") == 6.4


async def test_the_discount_counts_from_its_start():
    world, seen = World(), []

    async def origin_tokens(tenant_id, *, period=None, since=None):
        seen.append((period, since))
        return {"tenant": 0 if since else 10}
    world.origin_tokens = origin_tokens
    assert await biller(world, own_key_since=77.0).bill_tenant("acme") == 6.4
    assert seen == [("2031-04", 77.0), ("2031-04", None)]


# ── which period ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("period", ["2031-4", "04/2031", "2031-13", "2031-00", "2031-04 ",
                                    "٢٠٣١-٠٤", 203104],
                         ids=["short", "slashes", "month-13", "month-0", "blank", "digits", "int"])
async def test_a_period_that_is_not_one_reads_as_an_error_not_as_a_clean_month(period):
    world = World()
    with pytest.raises(ValueError, match="YYYY-MM"):
        await biller(world).settle("acme", period=period)
    with pytest.raises(ValueError, match="YYYY-MM"):
        await biller(world).bill_all(["acme"], period=period)
    with pytest.raises(ValueError, match="YYYY-MM"):
        await biller(world, closed_period=lambda: period).settle("acme")
    assert world.reads == []


async def test_a_period_still_accruing_is_not_charged():
    world = World()
    for call in (biller(world).settle, biller(world).bill_tenant):
        with pytest.raises(PeriodNotClosed):
            await call("acme", period="2031-05")
    with pytest.raises(PeriodNotClosed):
        await biller(world).bill_all(["acme"], period="2031-05")
    for flag in (False, 1):
        with pytest.raises(PeriodNotClosed):
            await biller(world).settle("acme", period="2031-05", charge_open_period=flag)
        with pytest.raises(PeriodNotClosed):
            await biller(world).bill_all(["acme"], period="2031-05", charge_open_period=flag)
    assert world.claimed == set()
    assert await biller(world).bill_tenant("acme", period="2031-05", charge_open_period=True) == 6.4
    out = await biller(world).bill_all(["globex"], period="2031-05", charge_open_period=True)
    assert out["billed"] == 1


@pytest.mark.parametrize("tenant_id", ["", "  ", None], ids=["empty", "blank", "none"])
async def test_a_charge_belongs_to_somebody(tenant_id):
    with pytest.raises(ValueError, match="tenant_id"):
        await biller(World()).settle(tenant_id)


# ── what a failure leaves behind ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("claim", [False, None, 1, "true"], ids=["false", "none", "one", "text"])
async def test_only_a_claim_that_is_true_goes_on(claim):
    world = World()

    async def claim_overage(tenant_id, period):
        return claim
    world.claim_overage = claim_overage
    with pytest.raises(OverageUnsettled):
        await biller(world).settle("acme")
    taken = await biller(world, claim_proves_charge=True).settle("acme")
    assert (taken.status, taken.item_id) == (OverageStatus.ALREADY_BILLED, "")
    assert world.sent == []


async def test_a_rejected_charge_gives_the_period_back(caplog):
    world = World(script=["rejected"])
    with pytest.raises(ChargeRejected):
        await biller(world).settle("acme")
    assert world.claimed == set() and "event=overage_charge_failed" in caplog.text
    assert await biller(world).bill_tenant("acme") == 6.4
    assert len(world.items) == 1
    again = World(script=["rejected"])
    with pytest.raises(ChargeRejected):
        await biller(again, is_conflict=lambda exc: True).settle("acme")
    assert again.claimed == set()


@pytest.mark.parametrize("what, items", [("never arrived", 0), ("answer lost", 1)])
async def test_an_unknown_outcome_keeps_the_claim_and_is_never_sent_again(what, items, caplog):
    world = World(script=[what], key_ttl=0)
    with pytest.raises(OverageUnsettled) as caught:
        await biller(world).settle("acme")
    assert (caught.value.tenant_id, caught.value.period) == ("acme", "2031-04")
    assert "acme" not in str(caught.value) and caught.value.__suppress_context__
    assert "event=overage_unsettled tenant=acme" in caplog.text and "acct-9" not in caplog.text
    assert world.claimed == {("acme", "2031-04")} and world.audits == []
    if items:                                          # the provider has it: that settles it
        assert (await biller(world).settle("acme")).item_id == "item-0"
    else:
        with pytest.raises(OverageUnsettled):
            await biller(world).settle("acme")
    assert len(world.items) == items and len(world.sent) == 1


async def test_every_claim_held_with_no_charge_is_named_on_every_run():
    """3,620 tenants, 479 of them claimed and never charged: 240 by a run that died before it sent
    anything, 239 rejected by the provider while the store could not give the claim back."""
    tenants = [f"t{i}" for i in range(3_620)]
    died, stuck = set(tenants[::15][:240]), set(tenants[1::15][:239])
    world = World()
    world.claimed = {(t, "2031-04") for t in died}
    create, release = world.create_invoice_item, world.release_overage

    async def create_invoice_item(customer_id, *, idempotency_key, **kw):
        if idempotency_key.split(":")[1] in stuck:
            raise ChargeRejected()
        return await create(customer_id, idempotency_key=idempotency_key, **kw)

    async def release_overage(tenant_id, period):
        raise ProviderTimeout("store")
    world.create_invoice_item, world.release_overage = create_invoice_item, release_overage
    first = await biller(world).bill_all(tenants)
    assert (first["billed"], first["failed"]) == (3_141, 479)
    assert set(first["unsettled"]) == died | stuck and len(first["unsettled"]) == 479
    world.release_overage = release
    second = await biller(world).bill_all(tenants)
    assert (second["billed"], set(second["unsettled"])) == (0, died | stuck)
    silent = await biller(world, claim_proves_charge=True).bill_all(tenants)
    assert (silent["failed"], "unsettled" in silent) == (0, False)
    assert len(world.items) == 3_141


@pytest.mark.parametrize("known", [None, "", "  ", 7, ProviderTimeout("acct-9")],
                         ids=["none", "empty", "blank", "number", "error"])
async def test_only_an_item_id_proves_a_charge(known, caplog):
    async def charge_of(tenant_id, period):
        if isinstance(known, Exception):
            raise known
        return known
    world = World()
    world.claimed = {("acme", "2031-04")}
    with pytest.raises(OverageUnsettled) as caught:
        await biller(world, charge_of=charge_of).settle("acme")
    assert "event=overage_claim_without_charge tenant=acme period=2031-04" in caplog.text
    assert "acct-9" not in caplog.text + str(caught.value) and "acme" not in str(caught.value)
    assert world.sent == [] and world.claimed == {("acme", "2031-04")}


def test_a_biller_that_charges_can_tell_a_claim_from_a_charge():
    world = World()
    args = dict(terms_of=unchanged(Store(None)), customer_of=len, closed_period=str, exempt=(),
                currency="eur")
    for wrong in ({}, {"claim_proves_charge": 1},
                  {"charge_of": world.charge_of, "claim_proves_charge": True}):
        with pytest.raises(TypeError, match="charge_of"):
            OverageBiller(world, None, world, **args, charge=True, **wrong)
    OverageBiller(world, None, world, **args)                              # a rehearsal claims nothing


async def test_the_option_that_releases_can_charge_twice():
    world = World(script=["answer lost"], key_ttl=86_400)
    risky = biller(world, release_on_unknown_outcome=True)
    with pytest.raises(ProviderTimeout):
        await risky.settle("acme")
    assert world.claimed == set()
    world.now = 90_000.0                              # the provider has forgotten the key
    assert await risky.bill_tenant("acme") == 6.4
    assert len(world.items) == 2
    truthy = World(script=["answer lost"])
    with pytest.raises(OverageUnsettled):
        await biller(truthy, release_on_unknown_outcome=1).settle("acme")
    assert truthy.claimed


async def test_a_key_used_with_another_amount_was_charged_before(caplog):
    world = World()
    world.keys["overage:acme:2031-04"] = (0.0, 9.99, "item-old")
    for kw in ({}, {"release_on_unknown_outcome": True}):
        world.claimed.clear()
        out = await biller(world, **kw).settle("acme")
        assert out == OverageOutcome("acme", "2031-04", OverageStatus.CONFLICT, tokens=2_000_000)
        assert world.claimed == {("acme", "2031-04")} and world.items == []
    assert "event=overage_idempotency_conflict" in caplog.text and "acct-9" not in caplog.text
    assert is_idempotency_conflict(IdempotencyError()) and not is_idempotency_conflict(ValueError())
    with pytest.raises(OverageUnsettled):
        world.claimed.clear()
        await biller(world, is_conflict=lambda exc: 1).settle("acme")


async def test_the_invoice_line_is_written_before_the_claim():
    seen = []

    async def describe(charge):
        seen.append(charge)
        return "linha"
    world = World(own=0.5)
    await biller(world, describe=describe).settle("acme")
    assert world.sent[0][3] == "linha"
    assert seen == [OverageCharge(tenant_id="acme", period="2031-04", tokens=2_000_000,
                                  tokens_on_own_key=1_000_000, full_rate_tokens=1_000_000, amount=4.48,
                                  currency="eur")]
    with pytest.raises(AttributeError):
        seen[0].amount = 0.0
    assert await default_description(seen[0]) == "Overage 2031-04: 2,000,000 tokens"

    async def blank(charge):
        return " "

    async def nothing(charge):
        return None
    for broken, error in ((blank, ValueError), (nothing, ValueError),
                          (lambda charge: 1 / 0, ZeroDivisionError)):
        world = World()
        with pytest.raises(error):
            await biller(world, describe=broken).settle("acme")
        assert world.claimed == set() and world.sent == []


async def test_a_failed_audit_does_not_undo_a_charge(caplog):
    async def broken(*_row):
        raise ProviderTimeout("acct-9")
    world = World()
    assert await biller(world, audit=broken).bill_tenant("acme") == 6.4
    assert "event=overage_audit_failed" in caplog.text and "acct-9" not in caplog.text
    caplog.clear()
    assert await biller(World(), audit=None).bill_tenant("acme") == 6.4
    assert caplog.records == []


def test_who_is_exempt_and_the_currency_have_no_default():
    args = dict(terms_of=len, customer_of=len, closed_period=str)
    for missing in ({"currency": "eur"}, {"exempt": ()}):
        with pytest.raises(TypeError):
            OverageBiller(None, None, None, **args, **missing)
    with pytest.raises(TypeError, match="exempt"):
        OverageBiller(None, None, None, **args, currency="eur", exempt="acme")
    for blank in ("", " ", None):
        with pytest.raises(ValueError, match="currency"):
            OverageBiller(None, None, None, **args, exempt=(), currency=blank)


def test_the_key_of_a_period_and_the_statuses_never_change_shape():
    assert overage_key("acme", "2031-04") == "overage:acme:2031-04"
    assert [s.value for s in OverageStatus] == [
        "charged", "rehearsed", "already_billed", "conflict", "exempt", "no_subscription", "no_rate",
        "no_allowance", "no_customer", "within_allowance", "below_one_cent"]


# ── a whole run ───────────────────────────────────────────────────────────────────────────────


async def test_one_failure_never_stops_the_others(caplog):
    world = World({"a": 4_000_000, "b": ProviderTimeout("acct-9"), "c": 3_000_000, "d": 1})
    out = await biller(world).bill_all(["a", "b", "c", "d"])
    assert out == {"billed": 2, "failed": 1, "total": 9.6, "dry_run": False}
    assert "event=overage_tenant_failed tenant=b" in caplog.text and "acct-9" not in caplog.text


async def test_a_run_names_the_charges_somebody_has_to_look_up():
    out = await biller(World(script=["answer lost", "rejected"])).bill_all(["a", "b", "c"])
    assert out == {"billed": 1, "failed": 2, "total": 6.4, "dry_run": False, "unsettled": ["a"]}


async def test_a_rehearsal_reports_what_it_would_charge_and_counts_each_tenant_once():
    world = World({"a": 4_000_000, "b": 1, "c": 3_000_000})
    out = await biller(world, charge=False).bill_all(["a", "b", "c", "a"], period="2031-03")
    assert out == {"billed": 0, "failed": 0, "total": 0.0, "dry_run": True, "would_bill": 2,
                   "would_total": 9.6, "would_charge": [
                       {"tenant_id": "a", "period": "2031-03", "tokens": 2_000_000, "amount": 6.4},
                       {"tenant_id": "c", "period": "2031-03", "tokens": 1_000_000, "amount": 3.2}]}


async def test_a_run_takes_a_collection_of_tenants():
    for one in ("acme", b"acme"):
        with pytest.raises(TypeError, match="tenant_ids"):
            await biller(World()).bill_all(one)


async def test_one_period_is_charged_at_most_once_whatever_happens():
    """Generated sequences: several workers, days apart, lost answers, killed workers, a provider
    that forgets its keys, usage that still moves. Per (tenant, period) there is at most one invoice
    item, and every item the provider holds has its claim kept."""
    rng = random.Random(41)
    faults = ["ok", "answer lost", "never arrived", "rejected", "killed before", "killed after"]
    seen = Counter()
    for _ in range(400):
        tenants = ["a", "b", "c"][:rng.randint(1, 3)]
        world = World({t: rng.choice([2_000_000, 2_500_000, 9_000_000]) for t in tenants},
                      script=[rng.choice(faults) for _ in range(12)],
                      key_ttl=rng.choice([1, 86_399, 10**9]), own=rng.choice([0.0, 0.3, 1.0]))
        for day in range(rng.randint(2, 5)):
            world.now = day * 86_400.0
            if rng.random() < 0.3:
                world.used[rng.choice(tenants)] += 700_000
            period = rng.choice(["2031-03", "2031-04"])
            runs = [biller(world).bill_all(tenants * 2, period=period)
                    for _ in range(rng.randint(1, 3))]
            for result in await asyncio.gather(*runs, return_exceptions=True):
                seen["killed" if isinstance(result, asyncio.CancelledError) else "run"] += 1
        per_period = Counter(key for key, _amount in world.items)
        assert max(per_period.values(), default=0) <= 1
        assert {tuple(key.split(":")[1:]) for key in per_period} <= world.claimed
        assert len(world.audits) <= len(world.items)
        seen["items"] += len(world.items)
        world.script.clear()
        for period in ("2031-03", "2031-04"):
            out = await biller(world).bill_all(tenants, period=period)
            held = {t for t, p in world.claimed if p == period}
            billed = {t for t in tenants if await world.charge_of(t, period)}
            assert set(out.get("unsettled", ())) == held - billed
            seen["unsettled"] += len(held - billed)
    assert seen["unsettled"] > 50 and seen["items"] > 300 and seen["killed"] > 50
