"""The pre-turn gate, over in-memory stores: what runs, what degrades, what is refused and why."""

import logging
from types import SimpleNamespace

import pytest
from guard_catalogue import (CATALOGUE, GROVE, SEED, Ledger, Monthly, Store, contact, plan,
                             subscription, tenant)

from cogno_meter import (BudgetInputs, BudgetReason, Subscription, evaluate_budget, live_plan_id,
                         subscription_expired)
from cogno_meter.guard import (AUDIT_ACTIONS, BudgetDecision, BudgetGuard, GuardPolicy, OnFailure,
                               PlanCatalogue, QuotaExceededError, TokenCapReason, UnverifiedReason,
                               default_text, estimate_overage_brl, runtime_limits)

NAN, INF = float("nan"), float("inf")
WRONG = [None, NAN, INF, -1, True, "0"]
WRONG_IDS = ["none", "nan", "inf", "negative", "bool", "text"]
REFUSE, ALLOW = OnFailure.REFUSE, OnFailure.ALLOW


class StoreDown(Exception):
    pass


DOWN = StoreDown("host=db.internal user=ana")


class Rig:
    """A guard over one tenant, with everything it wrote and told."""

    def __init__(self, *, who=None, sub=None, ledger=None, used=0, stored=None, policy=None,
                 catalogue=CATALOGUE, **kw):
        self.tenants = Store(tenant() if who is None else who)
        self.subs = Store(sub)
        self.ledger = Ledger() if ledger is None else ledger
        self.monthly = Monthly(used)
        self.identities = Store(stored)
        no_store = "identities" in kw and kw["identities"] is None
        policy = {**({"without_contact_records": True} if no_store else {}), **(policy or {})}
        self.audits, self.alerts, self.degraded = [], [], []
        args = dict(tenants=self.tenants, subscriptions=self.subs, events=self.ledger,
                    usage=self.monthly, identities=self.identities, catalogue=catalogue,
                    policy=GuardPolicy(**{"on_ledger_failure": REFUSE, **policy}),
                    plan_id_of=lambda s: getattr(s, "plan_id", None),
                    is_expired=lambda s: s.expired, period=lambda: "2031-04",
                    audit=self._audit, alert=self._alert, on_degraded=self.degraded.append)
        args.update(kw)
        self.guard = BudgetGuard(**args)

    async def _audit(self, *row):
        self.audits.append(row)

    async def _alert(self, tenant_id):
        self.alerts.append(tenant_id)

    async def allowed(self, identity=None, tenant_id="acme", **kw):
        return await self.guard.authorize_turn(tenant_id, identity, **kw)

    async def refused(self, identity=None, tenant_id="acme", **kw):
        with pytest.raises(QuotaExceededError) as caught:
            await self.guard.authorize_turn(tenant_id, identity, **kw)
        return caught.value


# ── what runs ─────────────────────────────────────────────────────────────────────────────────


async def test_a_turn_inside_every_limit_runs_on_the_plan_limits():
    rig, ctx = Rig(sub=subscription(), ledger=Ledger(spend=1.0)), SimpleNamespace(metadata={"k": 1})
    decision = await rig.allowed(contact(), ctx=ctx)
    assert decision.plan_limits == runtime_limits(GROVE)
    assert ctx.metadata == {"k": 1, "plan_limits": runtime_limits(GROVE)}
    assert (decision.degraded, decision.on_the_house, decision.warnings) == (False, False, [])
    assert rig.audits == rig.alerts == rig.degraded == []
    assert rig.monthly.calls == [("acme", "2031-04")]


async def test_a_context_without_metadata_is_left_alone():
    assert (await Rig().allowed(ctx=object())).plan_limits["plan_id"] == "seed"


async def test_the_spend_of_a_contact_is_always_scoped_to_its_tenant():
    rig = Rig()
    await rig.allowed(contact("ana"))
    assert rig.ledger.calls == [("tokens", "acme", None), ("tokens", "acme", "ana"),
                                ("spend", "acme", None), ("spend", "acme", "ana")]


async def test_only_the_ceilings_that_exist_are_read():
    rig = Rig(sub=subscription("sky"))
    await rig.allowed(contact())
    assert rig.ledger.calls == []


async def test_a_tenant_without_a_subscription_is_on_the_fallback_plan():
    assert (await Rig().allowed()).plan_limits["plan_id"] == "seed"
    assert (await Rig(subscriptions=None).allowed()).plan_limits["plan_id"] == "seed"
    assert (await Rig(used=600_000).refused()).reason is BudgetReason.MONTHLY_TOKENS


async def test_the_events_property_is_the_same_ledger():
    rig = Rig()
    assert rig.guard.events is rig.ledger


async def test_a_ceiling_eighty_percent_spent_is_a_warning():
    decision = await Rig(ledger=Ledger(spend=3.3), used=500_000).allowed()
    assert decision.warnings == ["tenant_daily_budget:80pct", "monthly_tokens:80pct"]


# ── refusals ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ledger, used, reason", [
    (Ledger(spend=4.0), 0, BudgetReason.TENANT_DAILY),
    (Ledger(contact_spend=0.3), 0, BudgetReason.IDENTITY_DAILY),
    (Ledger(tokens=150_000), 0, TokenCapReason.TENANT_DAILY_TOKENS),
    (Ledger(contact_tokens=90_000), 0, TokenCapReason.IDENTITY_DAILY_TOKENS),
    (Ledger(), 600_000, BudgetReason.MONTHLY_TOKENS),
], ids=["tenant-money", "contact-money", "tenant-tokens", "contact-tokens", "quota"])
async def test_reaching_a_limit_refuses_with_its_own_reason_and_audits_it(ledger, used, reason):
    rig, ctx = Rig(ledger=ledger, used=used), SimpleNamespace(metadata={})
    refusal = await rig.refused(contact(), ctx=ctx)
    assert refusal.reason is reason and refusal.message == default_text(reason) == str(refusal)
    (tenant_id, action, target, detail), = rig.audits
    assert (tenant_id, action, target) == ("acme", AUDIT_ACTIONS[reason], "ana")
    assert detail["reason"] == reason.value
    assert ctx.metadata == {}


async def test_just_below_every_limit_runs():
    ledger = Ledger(spend=3.99, contact_spend=0.29, tokens=149_999, contact_tokens=89_999)
    assert not (await Rig(ledger=ledger, used=599_999).allowed(contact())).degraded


async def test_a_token_refusal_carries_the_counts():
    rig = Rig(ledger=Ledger(contact_tokens=95_000))
    await rig.refused(contact())
    assert rig.audits[0][3] == {"reason": "identity_daily_tokens", "used": 95_000, "cap": 90_000}


@pytest.mark.parametrize("change, reason", [
    ({"status": "canceled"}, BudgetReason.SUBSCRIPTION_INACTIVE),
    ({"expired": True}, BudgetReason.SUBSCRIPTION_EXPIRED),
    ({"expired": None}, BudgetReason.SUBSCRIPTION_EXPIRED),
    ({"expired": 0}, BudgetReason.SUBSCRIPTION_EXPIRED)], ids=["status", "expired", "none", "zero"])
async def test_a_stopped_subscription_refuses_and_only_false_means_running(change, reason):
    assert (await Rig(sub=subscription(**change)).refused()).reason is reason


async def test_a_paid_plan_runs_past_its_quota_and_spend_in_sight_counts():
    assert not (await Rig(sub=subscription(), used=9_000_000).allowed()).degraded
    rig = Rig(used=590_000)
    await rig.allowed(pending_tokens=9_999)
    assert (await rig.refused(pending_tokens=10_000)).reason is BudgetReason.MONTHLY_TOKENS


async def test_the_contact_own_ceiling_is_read_from_the_store_or_the_identity():
    cheap = SimpleNamespace(extra={"daily_budget_brl": 0.1})
    rig = Rig(ledger=Ledger(contact_spend=0.2), stored=cheap)
    assert (await rig.refused(contact())).reason is BudgetReason.IDENTITY_DAILY
    assert rig.identities.calls == [("acme", "ana")]
    rig = Rig(ledger=Ledger(contact_spend=0.2), stored=cheap)
    await rig.allowed(contact(daily_budget_brl=0.25))
    assert rig.identities.calls == []
    for empty in (None, SimpleNamespace(extra=None), SimpleNamespace(extra={"other": 1})):
        await Rig(ledger=Ledger(contact_spend=0.2), stored=empty).allowed(contact())


async def test_a_guard_that_cannot_read_a_contacts_own_ceiling_is_not_built():
    """The record says 1.00 and the contact spent 20.00, on a plan whose ceiling is 25.00."""
    roomy = PlanCatalogue({"seed": plan(daily_budget_brl=0.0, identity_daily_budget_brl=25.0)},
                          fallback_id="seed")
    case = dict(catalogue=roomy, ledger=Ledger(contact_spend=20.0),
                stored=SimpleNamespace(extra={"daily_budget_brl": 1.0}))
    assert (await Rig(**case).refused(contact())).reason is BudgetReason.IDENTITY_DAILY
    with pytest.raises(TypeError, match="identities is required"):
        Rig(**case, identities=None, policy={"without_contact_records": False})
    wired = dict(tenants=None, catalogue=roomy, plan_id_of=str, is_expired=bool, period=str)
    with pytest.raises(TypeError, match="identities"):
        BudgetGuard(**wired, policy=GuardPolicy(on_ledger_failure=REFUSE))
    await Rig(**case, identities=None).allowed(contact())                  # given up, by name
    own = Rig(**case, identities=None)
    assert (await own.refused(contact(daily_budget_brl=1.0))).reason is BudgetReason.IDENTITY_DAILY


async def test_an_id_whose_stored_record_does_not_count_keeps_the_plan_ceiling():
    cheap = SimpleNamespace(extra={"daily_budget_brl": 0.1})
    ledger = Ledger(contact_spend=0.2)
    rig = Rig(ledger=ledger, stored=cheap, ignores_own_ceiling=lambda uid: uid == "panel")
    await rig.allowed(contact("panel"))
    assert rig.identities.calls == []
    await rig.refused(contact("ana"))
    await Rig(ledger=ledger, stored=cheap, ignores_own_ceiling=lambda uid: 1).refused(contact("panel"))


ADJUSTABLE = dict(sub=subscription("canopy"), ledger=Ledger(contact_spend=1.5))


@pytest.mark.parametrize("kw", [
    dict(), dict(stored=SimpleNamespace(extra={"daily_budget_brl": 1.2})), dict(identities=None),
    dict(ignores_own_ceiling=lambda uid: True)], ids=["plan", "stored", "no-store", "ignored"])
async def test_a_contact_ceiling_that_was_read_binds_on_an_adjustable_plan(kw):
    for policy in ({}, {"on_identity_failure": ALLOW}):
        rig = Rig(**{**ADJUSTABLE, **kw}, policy=policy)
        assert (await rig.refused(contact())).reason is BudgetReason.IDENTITY_DAILY
        if "identities" not in kw:
            own = await rig.refused(contact(daily_budget_brl=1.1))
            assert own.reason is BudgetReason.IDENTITY_DAILY


async def test_a_quota_of_one_token_is_a_quota():
    one = subscription("seed", monthly_token_limit=1, overage_price=0.0)
    await Rig(sub=one).allowed()
    assert (await Rig(sub=one, used=1).refused()).reason is BudgetReason.MONTHLY_TOKENS


async def test_a_stopped_plan_speaks_before_an_allowance_of_zero():
    sub = subscription(status="canceled", monthly_token_limit=0)
    assert (await Rig(sub=sub).refused()).reason is BudgetReason.SUBSCRIPTION_INACTIVE


async def test_an_exempt_tenant_has_no_plan_ceiling_and_no_quota_but_keeps_its_own():
    full = Ledger(spend=99.0, contact_spend=9.0, tokens=10**9, contact_tokens=10**9)
    rig = Rig(ledger=full, used=10**9, exempt_tenants=["acme"])
    await rig.allowed(contact())
    capped = Rig(who=tenant(daily_budget_brl=5.0), ledger=full, exempt_tenants=["acme"])
    assert (await capped.refused()).reason is BudgetReason.TENANT_DAILY


# ── nothing that could not be checked goes through ────────────────────────────────────────────


async def test_a_turn_that_belongs_to_nobody_is_refused():
    assert (await Rig().refused(tenant_id="")).reason is UnverifiedReason.TENANT
    unknown = Rig()
    unknown.tenants.value = None
    assert (await unknown.refused()).reason is UnverifiedReason.TENANT
    assert (await Rig(tenants=None).refused()).reason is UnverifiedReason.TENANT
    rig = Rig(policy={"on_unknown_tenant": ALLOW})
    ctx = SimpleNamespace(metadata={})
    assert (await rig.allowed(tenant_id="", ctx=ctx)).plan_limits == runtime_limits(SEED)
    assert ctx.metadata["plan_limits"]["plan_id"] == "seed"


@pytest.mark.parametrize("which", ["tenants", "subs"])
async def test_a_store_that_fails_refuses_by_name_and_keeps_its_text(which, caplog):
    rig = Rig()
    getattr(rig, which).value = DOWN
    with caplog.at_level(logging.DEBUG, logger="cogno_meter"):
        refusal = await rig.refused()
    assert refusal.reason is UnverifiedReason.STORE
    assert refusal.__context__ is None and "internal" not in caplog.text + str(refusal)
    assert "error=StoreDown" in caplog.text
    assert rig.audits == [("acme", "TURN_UNVERIFIED", "", {"reason": "store_unreadable"})]
    rig = Rig(policy={"raise_store_errors": True})
    getattr(rig, which).value = DOWN
    with pytest.raises(StoreDown):
        await rig.allowed()


async def test_a_question_that_fails_never_raises_its_own_text():
    rig = Rig(plan_id_of=_raise, policy={"raise_store_errors": True})
    assert (await rig.refused()).reason is UnverifiedReason.TERMS


async def test_the_option_that_raises_store_errors_raises_nothing_else():
    rig = Rig(ledger=Ledger(spend=DOWN), policy={"raise_store_errors": True})
    assert (await rig.refused()).reason is UnverifiedReason.LEDGER


SOURCES = {"tenant spend": dict(ledger=lambda v: Ledger(spend=v)),
           "contact spend": dict(ledger=lambda v: Ledger(contact_spend=v)),
           "tenant tokens": dict(ledger=lambda v: Ledger(tokens=v)),
           "contact tokens": dict(ledger=lambda v: Ledger(contact_tokens=v)),
           "month": dict(used=lambda v: v)}


def _with(source, value, **kw):
    return Rig(**{k: make(value) for k, make in SOURCES[source].items()}, **kw)


@pytest.mark.parametrize("source", SOURCES)
async def test_an_unreadable_ledger_refuses_unless_the_deployment_said_otherwise(source):
    rig = _with(source, DOWN)
    refusal = await rig.refused(contact())
    assert refusal.reason is UnverifiedReason.LEDGER
    assert refusal.message == "The usage limit could not be checked, so this request was not served."
    assert rig.audits == [("acme", "TURN_UNVERIFIED", "ana", {"reason": "ledger_unreadable"})]
    loose = _with(source, DOWN, policy={"on_ledger_failure": ALLOW})
    assert not (await loose.allowed(contact())).degraded


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("wrong", WRONG, ids=WRONG_IDS)
async def test_an_answer_that_is_not_a_number_is_refused_under_every_policy(source, wrong):
    for policy in ({}, {"on_ledger_failure": ALLOW, "lenient_records": True}):
        rig = _with(source, wrong, policy=policy)
        assert (await rig.refused(contact())).reason is UnverifiedReason.LEDGER


async def test_a_ledger_that_is_not_wired_is_an_unreadable_one():
    for missing in ("events", "usage"):
        assert (await Rig(**{missing: None}).refused()).reason is UnverifiedReason.LEDGER
    assert (await Rig(events=object()).refused()).reason is UnverifiedReason.LEDGER


async def test_a_fraction_of_a_token_is_not_a_count():
    for ledger, used in ((Ledger(tokens=1.5), 0), (Ledger(contact_tokens=1.5), 0), (Ledger(), 1.5)):
        assert (await Rig(ledger=ledger, used=used).refused(contact())
                ).reason is UnverifiedReason.LEDGER


@pytest.mark.parametrize("period", ["", "  ", None], ids=["empty", "blank", "none"])
async def test_without_a_period_the_quota_is_not_measured(period):
    assert (await Rig(period=lambda: period).refused()).reason is UnverifiedReason.LEDGER


async def test_without_the_ledger_the_other_limits_still_hold():
    policy = {"on_ledger_failure": ALLOW}
    rig = Rig(ledger=Ledger(spend=DOWN, contact_spend=0.4), policy=policy)
    assert (await rig.refused(contact())).reason is BudgetReason.IDENTITY_DAILY
    rig = Rig(used=DOWN, policy=policy)
    assert (await rig.refused(pending_tokens=600_000)).reason is BudgetReason.MONTHLY_TOKENS


@pytest.mark.parametrize("wrong", [None, NAN, INF, -1, True, "5"], ids=WRONG_IDS)
async def test_pending_tokens_that_are_not_a_count_refuse(wrong):
    assert (await Rig().refused(pending_tokens=wrong)).reason is UnverifiedReason.PENDING


async def test_the_lenient_pending_tokens_never_lower_the_count():
    rig = Rig(used=599_990, policy={"lenient_records": True})
    await rig.allowed(pending_tokens=-50)
    await rig.allowed(pending_tokens=None)
    assert (await rig.refused(pending_tokens="10")).reason is BudgetReason.MONTHLY_TOKENS
    assert (await Rig(used=600_000, policy={"lenient_records": True}).refused(
        pending_tokens=-50)).reason is BudgetReason.MONTHLY_TOKENS
    assert (await rig.refused(pending_tokens="x")).reason is UnverifiedReason.PENDING


@pytest.mark.parametrize("who, stored", [
    (tenant(daily_budget_brl="9"), None), (SimpleNamespace(settings=[1]), None),
    (tenant(), SimpleNamespace(extra={"daily_budget_brl": NAN})),
    (tenant(), SimpleNamespace(extra=["x"]))], ids=["text", "settings", "stored-nan", "stored-list"])
async def test_a_ceiling_nobody_can_read_refuses(who, stored):
    assert (await Rig(who=who, stored=stored).refused(contact())).reason is UnverifiedReason.CEILING


async def test_a_mistyped_ceiling_is_read_only_by_option():
    policy = {"lenient_records": True}
    text = Rig(who=tenant(daily_budget_brl="2.5"), ledger=Ledger(spend=2.5), policy=policy)
    assert (await text.refused()).reason is BudgetReason.TENANT_DAILY
    await Rig(who=tenant(daily_budget_brl="x"), ledger=Ledger(spend=2.5), policy=policy).allowed()


async def test_an_unusable_ceiling_on_the_identity_is_not_replaced_by_the_stored_one():
    rig = Rig(stored=SimpleNamespace(extra={"daily_budget_brl": 0.2}))
    assert (await rig.refused(contact(daily_budget_brl=NAN))).reason is UnverifiedReason.CEILING
    assert rig.identities.calls == []


async def test_a_contact_record_that_fails_refuses_and_its_id_stays_out_of_the_log(caplog):
    with caplog.at_level(logging.DEBUG, logger="cogno_meter"):
        assert (await Rig(stored=DOWN).refused(contact("ana"))).reason is UnverifiedReason.IDENTITY
        await Rig(stored=DOWN, digest=lambda uid: f"d{len(uid)}").refused(contact("ana"))
        await Rig(stored=DOWN, digest=lambda uid: 1 / 0).refused(contact("ana"))
    assert "ana" not in caplog.text and "internal" not in caplog.text
    told = [r.getMessage().split("user=")[1].split()[0] for r in caplog.records
            if "event=budget_identity_error" in r.getMessage()]
    assert told == ["-", "d3", "-"]


async def test_a_failed_contact_record_by_option_drops_only_an_adjustable_ceiling():
    spent = Ledger(contact_spend=5.0)
    policy = {"on_identity_failure": ALLOW}
    adjustable = Rig(sub=subscription("canopy"), stored=DOWN, ledger=spent, policy=policy)
    assert not (await adjustable.allowed(contact())).degraded
    assert ("spend", "acme", "ana") not in spent.calls
    fixed = Rig(stored=DOWN, ledger=spent, policy=policy)
    assert (await fixed.refused(contact())).reason is BudgetReason.IDENTITY_DAILY


async def test_a_contact_without_an_id_cannot_be_measured():
    assert (await Rig().refused(contact(""))).reason is UnverifiedReason.IDENTITY
    tokens_only = PlanCatalogue({"seed": plan(identity_daily_budget_brl=0.0)}, fallback_id="seed")
    assert (await Rig(catalogue=tokens_only).refused(contact(""))).reason is UnverifiedReason.IDENTITY
    money_only = PlanCatalogue({"seed": plan(identity_daily_token_cap_pct=0.0)}, fallback_id="seed")
    assert (await Rig(catalogue=money_only).refused(contact(""))).reason is UnverifiedReason.IDENTITY
    await Rig(sub=subscription("sky")).allowed(contact(""))
    for nobody in ("", None):
        rig = Rig(policy={"on_identity_failure": ALLOW})
        await rig.allowed(contact(nobody))
        assert [who for _k, _t, who in rig.ledger.calls] == [None, None]
        assert rig.identities.calls == []


@pytest.mark.parametrize("change", [
    {"status": None}, {"status": ""}, {"status": 1}, {"monthly_token_limit": "900"},
    {"monthly_token_limit": -5}, {"monthly_token_limit": NAN}, {"overage_price": NAN},
    {"overage_price": INF}, {"overage_price": True}, {"overage_price": "3"}, {"overage_price": -1}],
    ids=lambda c: "-".join(f"{k}={v}" for k, v in c.items()))
async def test_an_unreadable_contract_refuses(change):
    assert (await Rig(sub=subscription(**change)).refused()).reason is UnverifiedReason.TERMS


@pytest.mark.parametrize("question", ["plan_id_of", "is_expired"])
async def test_a_question_that_fails_is_not_a_yes(question):
    def broken(_sub):
        raise StoreDown("text")
    assert (await Rig(sub=subscription(), **{question: broken}).refused()
            ).reason is UnverifiedReason.TERMS


# ── the contract's own terms ──────────────────────────────────────────────────────────────────


async def test_the_contract_terms_win_over_the_plan():
    small = subscription("seed", monthly_token_limit=900_000)
    await Rig(sub=small, used=700_000).allowed()
    priced = subscription("seed", monthly_token_limit=1_000, overage_price=2.0)
    await Rig(sub=priced, used=700_000).allowed()


async def test_the_daily_token_ceilings_come_from_the_contract_quota():
    sub = subscription("seed", monthly_token_limit=400_000, overage_price=0.0)
    assert (await Rig(sub=sub, ledger=Ledger(tokens=100_000)).refused()
            ).reason is TokenCapReason.TENANT_DAILY_TOKENS
    await Rig(sub=sub, ledger=Ledger(tokens=99_999)).allowed()


async def test_an_agreed_price_of_zero_stops_at_the_allowance():
    sub = subscription(monthly_token_limit=1_000, overage_price=0.0)
    assert (await Rig(sub=sub, used=1_000).refused()).reason is BudgetReason.MONTHLY_TOKENS
    await Rig(sub=sub, used=1_000, policy={"zero_terms_mean_plan": True}).allowed()


@pytest.mark.parametrize("price", [0.0, 0.5, 3.0])
@pytest.mark.parametrize("used", [0, 1, 50_000_000])
@pytest.mark.parametrize("where", ["contract", "plan"])
async def test_an_allowance_of_zero_is_no_quota_here_and_in_the_pure_decision(where, used, price):
    """Eighteen turns: the zero in the contract or in the plan, whatever was used and at any price."""
    open_plan = plan("grove", monthly_token_limit=0, overage_price=price, daily_token_cap_pct=0.0,
                     identity_daily_token_cap_pct=0.0)
    terms = dict(monthly_token_limit=0, overage_price=price) if where == "contract" else {}
    catalogue = CATALOGUE if where == "contract" else PlanCatalogue({"grove": open_plan},
                                                                    fallback_id="grove")
    rig = Rig(sub=subscription(**terms), used=used, catalogue=catalogue)
    assert (await rig.allowed()).warnings == [] and rig.monthly.calls == []
    pure = evaluate_budget(BudgetInputs(monthly_token_limit=0, monthly_tokens_used=used,
                                        overage_price=price))
    assert (pure.blocked, pure.warnings) == (False, [])


async def test_an_allowance_of_zero_lifts_the_quota_and_nothing_else():
    zero = subscription(monthly_token_limit=0)
    full = Rig(sub=zero, ledger=Ledger(tokens=500_000))                    # a quarter of the plan's
    assert (await full.refused()).reason is TokenCapReason.TENANT_DAILY_TOKENS
    assert (await Rig(sub=zero, ledger=Ledger(spend=12.0)).refused()
            ).reason is BudgetReason.TENANT_DAILY


@pytest.mark.parametrize("absent", [None, "", False, [], -5],
                         ids=["none", "blank", "false", "list", "negative"])
async def test_an_allowance_nobody_stated_is_the_plans_and_never_no_quota(absent):
    policy = {"lenient_records": True}                  # the strict reading refuses all but None
    sub = subscription("seed", monthly_token_limit=absent)
    assert (await Rig(sub=sub, used=600_000, policy=policy).refused()
            ).reason is BudgetReason.MONTHLY_TOKENS
    await Rig(sub=sub, used=479_999, policy=policy).allowed()


async def test_the_librarys_own_subscription_with_no_allowance_is_held_to_the_plans():
    """A plan of 600,000 tokens with no daily ceiling, and a row that says only which plan it is: 260
    million were served, and nobody was charged for one."""
    no_days = plan(daily_budget_brl=0.0, identity_daily_budget_brl=0.0, daily_token_cap_pct=0.0,
                   identity_daily_token_cap_pct=0.0, daily_caps_fixed=False,
                   identity_daily_caps_fixed=False)
    bare = Subscription("acme", "seed", status="active")
    kw = dict(sub=bare, catalogue=PlanCatalogue({"seed": no_days}, fallback_id="seed"),
              plan_id_of=lambda s: live_plan_id(s, default_plan_id="seed"),
              is_expired=subscription_expired)
    assert estimate_overage_brl(260_000_000, bare, plan=no_days) == 0.0
    for used in (600_000, 260_000_000):
        assert (await Rig(used=used, **kw).refused()).reason is BudgetReason.MONTHLY_TOKENS
    await Rig(used=599_999, **kw).allowed()


async def test_the_legacy_zero_means_the_plan_by_option():
    legacy = Rig(sub=subscription(monthly_token_limit=0, overage_price=0.0),
                 policy={"zero_terms_mean_plan": True}, used=1_999_999)
    assert (await legacy.allowed()).warnings == ["monthly_tokens:80pct"]


async def test_a_negotiated_term_above_zero_is_never_replaced_by_the_plan():
    policy = {"zero_terms_mean_plan": True}
    small = subscription("seed", monthly_token_limit=1, overage_price=0.0)
    assert (await Rig(sub=small, used=1, policy=policy).refused()
            ).reason is BudgetReason.MONTHLY_TOKENS
    cheap = subscription("seed", monthly_token_limit=1, overage_price=0.5)
    await Rig(sub=cheap, used=700_000, policy=policy).allowed()


async def test_a_price_without_an_allowance_grants_no_permission():
    sub = subscription("seed", overage_price=2.0)
    assert (await Rig(sub=sub, used=600_000).refused()).reason is BudgetReason.MONTHLY_TOKENS


async def test_an_agreed_price_of_zero_stops_at_the_plans_allowance_too():
    """No allowance in the contract, a price of zero, fifty million tokens used of two million."""
    free = subscription(overage_price=0.0)
    assert estimate_overage_brl(50_000_000, free, plan=GROVE) == 0.0       # nobody pays for them
    assert (await Rig(sub=free, used=50_000_000).refused()).reason is BudgetReason.MONTHLY_TOKENS
    assert (await Rig(sub=free, used=2_000_000).refused()).reason is BudgetReason.MONTHLY_TOKENS
    await Rig(sub=free, used=1_999_999).allowed()
    legacy = subscription(monthly_token_limit=0, overage_price=0.0)        # here zero is "not stated"
    await Rig(sub=legacy, used=50_000_000, policy={"zero_terms_mean_plan": True}).allowed()


@pytest.mark.parametrize("price", [None, 0.0, 0.5])
@pytest.mark.parametrize("limit", [None, 2_000_000])
async def test_what_runs_past_the_quota_is_what_is_billed(limit, price):
    sub = subscription(monthly_token_limit=limit, overage_price=price)
    owed = estimate_overage_brl(50_000_000, sub, plan=GROVE)
    if owed:
        await Rig(sub=sub, used=50_000_000).allowed()
    else:
        assert (await Rig(sub=sub, used=50_000_000).refused()
                ).reason is BudgetReason.MONTHLY_TOKENS


async def test_a_negative_price_read_leniently_is_not_stated():
    sub = subscription(monthly_token_limit=1_000, overage_price=-1)
    await Rig(sub=sub, used=5_000, policy={"lenient_records": True}).allowed()


async def test_the_lenient_contract_is_an_option():
    lenient = {"lenient_records": True, "zero_terms_mean_plan": True}
    for change in ({"status": None}, {"status": ""}, {"monthly_token_limit": "900"},
                   {"monthly_token_limit": -5}, {"overage_price": "x"}):
        await Rig(sub=subscription(**change), policy=lenient, used=10**7).allowed()
    stopped = Rig(sub=subscription(status="canceled"), policy=lenient)
    assert (await stopped.refused()).reason is BudgetReason.SUBSCRIPTION_INACTIVE


# ── degrading ─────────────────────────────────────────────────────────────────────────────────

SOFT = {"degrade_multiple": 1.5}


async def test_a_crossed_tenant_ceiling_degrades_until_the_second_limit():
    rig = Rig(ledger=Ledger(spend=5.0), policy=SOFT, render=lambda reason, who: "come back later")
    decision = await rig.allowed(contact())
    assert decision.degraded and decision.degrade_reason == "tenant_daily_budget"
    assert (decision.degrade_bound.limit, decision.degrade_message) == (6.0, "come back later")
    assert rig.degraded == [decision.degrade_bound] and rig.alerts == []
    assert rig.audits == [("acme", "TURN_DEGRADED_OVER_CEILING", "ana", {
        "reason": "tenant_daily_budget", "ceiling": 4.0, "spend": 5.0, "limit": 6.0,
        "allowance": 2.0})]


async def test_past_the_second_limit_it_refuses_and_tells():
    rig = Rig(ledger=Ledger(spend=6.0), policy=SOFT)
    assert (await rig.refused()).reason is BudgetReason.TENANT_DAILY
    assert rig.alerts == ["acme"] and rig.degraded == []
    assert rig.audits[0][3] == {"reason": "tenant_daily_budget", "bound_exhausted": True,
                                "ceiling": 4.0, "limit": 6.0, "spend": 6.0}


async def test_by_default_there_is_no_second_limit():
    assert (await Rig(ledger=Ledger(spend=4.0)).refused()).reason is BudgetReason.TENANT_DAILY


async def test_a_tenant_cannot_stretch_its_own_ceiling():
    who = tenant(budget_degrade_multiple=50.0)
    assert (await Rig(who=who, ledger=Ledger(spend=6.0), policy=SOFT).refused()).reason \
        is BudgetReason.TENANT_DAILY
    more = Rig(who=who, ledger=Ledger(spend=6.0), policy={**SOFT, "highest_degrade_multiple": 2.0})
    assert (await more.allowed()).degrade_bound.limit == 8.0
    text = Rig(who=tenant(budget_degrade_multiple="1.4"), ledger=Ledger(spend=5.0),
               policy={**SOFT, "lenient_records": True})
    assert (await text.allowed()).degrade_bound.limit == pytest.approx(5.6)


@pytest.mark.parametrize("ledger, used, change, reason", [
    (Ledger(spend=13.0, contact_spend=0.9), 0, {}, BudgetReason.IDENTITY_DAILY),
    (Ledger(spend=13.0), 0, {"status": "canceled"}, BudgetReason.SUBSCRIPTION_INACTIVE),
    (Ledger(spend=13.0), 0, {"expired": True}, BudgetReason.SUBSCRIPTION_EXPIRED),
    (Ledger(spend=13.0), 9_000, {"monthly_token_limit": 9_000, "overage_price": 0.0},
     BudgetReason.MONTHLY_TOKENS)], ids=["contact", "inactive", "expired", "quota"])
async def test_a_ceiling_that_degrades_never_hides_one_that_refuses(ledger, used, change, reason):
    rig = Rig(sub=subscription(**change), ledger=ledger, used=used, policy=SOFT)
    assert (await rig.refused(contact())).reason is reason
    assert rig.degraded == [] and len(rig.audits) == 1


# ── maintenance turns and exemptions ──────────────────────────────────────────────────────────


async def test_a_maintenance_turn_without_tokens_runs_on_the_house():
    rig = Rig(used=600_000)
    decision = await rig.allowed(contact(), maintenance=True)
    assert (decision.on_the_house, decision.subsidy_reason) == (True, "monthly_tokens")
    assert rig.audits == [("acme", "TURN_ON_THE_HOUSE", "ana", {"reason": "monthly_tokens"})]
    for flag in (1, "yes"):
        assert (await rig.refused(maintenance=flag)).reason is BudgetReason.MONTHLY_TOKENS


@pytest.mark.parametrize("change", [{"status": "canceled"}, {"expired": True}], ids=["status", "date"])
async def test_a_maintenance_turn_on_a_stopped_plan_runs_and_the_tenant_pays(change):
    rig = Rig(sub=subscription(**change))
    decision = await rig.allowed(maintenance=True)
    assert not decision.on_the_house and rig.audits == []


@pytest.mark.parametrize("change", [{"status": "canceled"}, {"expired": True}], ids=["status", "date"])
async def test_a_stopped_plan_does_not_hide_an_empty_quota(change):
    sub = subscription("seed", **change)
    assert (await Rig(sub=sub, used=600_000).allowed(maintenance=True)).on_the_house
    hidden = Rig(sub=sub, used=600_000, policy={"waived_limit_hides_ceiling": True})
    assert not (await hidden.allowed(maintenance=True)).on_the_house


WAIVED = [("exempt", dict(who=tenant(daily_budget_brl=4.0), used=600_000, exempt_tenants=["acme"]), False),
          ("no tokens", dict(used=600_000), True),
          ("stopped plan", dict(sub=subscription("seed", status="canceled")), True)]


@pytest.mark.parametrize("kw, maintenance", [w[1:] for w in WAIVED], ids=[w[0] for w in WAIVED])
async def test_a_limit_that_is_waived_does_not_waive_the_daily_ceiling(kw, maintenance):
    spent = Rig(ledger=Ledger(spend=6.0), policy=SOFT, **kw)
    assert (await spent.refused(maintenance=maintenance)).reason is BudgetReason.TENANT_DAILY
    assert [row[1] for row in spent.audits] == ["TENANT_DAILY_BUDGET_EXCEEDED"]
    crossed = Rig(ledger=Ledger(spend=5.0), policy=SOFT, **kw)
    assert (await crossed.allowed(maintenance=maintenance)).degraded
    hidden = Rig(ledger=Ledger(spend=6.0), policy={**SOFT, "waived_limit_hides_ceiling": True}, **kw)
    assert not (await hidden.allowed(maintenance=maintenance)).degraded


async def test_the_option_that_hides_needs_something_waived():
    policy = {**SOFT, "waived_limit_hides_ceiling": True}
    for maintenance in (False, True):
        crossed = Rig(ledger=Ledger(spend=5.0), policy=policy)
        assert (await crossed.allowed(maintenance=maintenance)).degraded
        spent = Rig(ledger=Ledger(spend=6.0), policy=policy)
        assert (await spent.refused(maintenance=maintenance)).reason is BudgetReason.TENANT_DAILY


async def test_the_option_that_hides_still_refuses_what_is_not_waived():
    rig = Rig(ledger=Ledger(spend=5.0, contact_spend=0.4), used=600_000,
              policy={**SOFT, "waived_limit_hides_ceiling": True})
    assert (await rig.refused(contact(), maintenance=True)).reason is BudgetReason.IDENTITY_DAILY
    both = Rig(ledger=Ledger(spend=5.0), sub=subscription("seed", status="canceled"), used=600_000,
               policy={**SOFT, "waived_limit_hides_ceiling": True})
    assert not (await both.allowed(maintenance=True)).on_the_house
    only = Rig(ledger=Ledger(contact_spend=0.4), used=600_000,
               policy={"waived_limit_hides_ceiling": True})
    assert (await only.refused(contact(), maintenance=True)).reason is BudgetReason.IDENTITY_DAILY


# ── spend that is not the tenant's to pay ─────────────────────────────────────────────────────


def excluding(value):
    async def excluded(tenant_id, who):
        assert (tenant_id, who.settings) == ("acme", {})
        if isinstance(value, Exception):
            raise value
        return value
    return excluded


async def test_excluded_spend_does_not_count():
    await Rig(ledger=Ledger(spend=6.0), excluded_spend=excluding(3.0)).allowed()
    await Rig(ledger=Ledger(spend=6.0), excluded_spend=excluding(6.0)).allowed()
    small = tenant(daily_budget_brl=0.9)

    async def most(tenant_id, who):
        return 5.5
    await Rig(who=small, ledger=Ledger(spend=6.0), excluded_spend=most).allowed()
    assert (await Rig(who=small, ledger=Ledger(spend=6.5), excluded_spend=most).refused()
            ).reason is BudgetReason.TENANT_DAILY


@pytest.mark.parametrize("value", [None, 0.0, 1.9, 6.1, NAN, INF, -9.0, True, "6", DOWN],
                         ids=["none", "zero", "little", "more-than-all", "nan", "inf", "negative",
                              "bool", "text", "error"])
async def test_an_exclusion_that_cannot_be_trusted_grants_nothing(value):
    rig = Rig(ledger=Ledger(spend=6.0), excluded_spend=excluding(value))
    assert (await rig.refused()).reason is BudgetReason.TENANT_DAILY


async def test_the_clamp_is_an_option():
    await Rig(ledger=Ledger(spend=6.0), excluded_spend=excluding(6.1),
              policy={"clamp_excluded_spend": True}).allowed()


# ── texts, hooks, policy ──────────────────────────────────────────────────────────────────────


async def test_the_deployment_writes_the_refusal_and_knows_the_tenant():
    seen = []

    def render(reason, who):
        seen.append((reason, who))
        return "texto"
    rig = Rig(ledger=Ledger(spend=4.0), render=render)
    assert (await rig.refused()).message == "texto"
    rig.ledger.spend = DOWN
    assert (await rig.refused()).message == "texto"
    rig.tenants.value = DOWN
    assert (await rig.refused()).message == "texto"
    assert [r for r, _ in seen] == [BudgetReason.TENANT_DAILY, UnverifiedReason.LEDGER,
                                    UnverifiedReason.STORE]
    assert seen[0][1] is seen[1][1] is not None and seen[2][1] is None


def _raise(*_args):
    raise StoreDown("text")


@pytest.mark.parametrize("render", [_raise, lambda r, t: "", lambda r, t: None],
                         ids=["raises", "blank", "none"])
async def test_a_wording_bug_never_changes_the_verdict(render):
    assert (await Rig(ledger=Ledger(spend=4.0), render=render).refused()
            ).message == "The usage limit was reached, so this request was not served."


def test_the_default_texts():
    stopped = "The subscription is not active, so this request was not served."
    assert default_text(BudgetReason.SUBSCRIPTION_EXPIRED) == stopped
    assert default_text(BudgetReason.SUBSCRIPTION_INACTIVE) == stopped
    assert default_text(TokenCapReason.TENANT_DAILY_TOKENS) == default_text(BudgetReason.TENANT_DAILY)


async def test_a_hook_that_fails_costs_nothing(caplog):
    async def broken(*_args):
        raise StoreDown("text of the store")
    rig = Rig(ledger=Ledger(spend=5.0), policy=SOFT, audit=broken, alert=broken, on_degraded=_raise)
    with caplog.at_level(logging.DEBUG, logger="cogno_meter"):
        assert (await rig.allowed()).degraded
        rig.ledger.spend = 6.0
        assert (await rig.refused()).reason is BudgetReason.TENANT_DAILY
    assert "hook=on_degraded" in caplog.text and "hook=alert" in caplog.text
    assert "event=budget_audit_failed" in caplog.text and "text of" not in caplog.text


async def test_the_hooks_are_optional(caplog):
    rig = Rig(ledger=Ledger(spend=5.0), policy=SOFT, audit=None, alert=None, on_degraded=None)
    assert (await rig.allowed()).degraded
    rig.ledger.spend = 6.0
    await rig.refused()
    assert "failed" not in caplog.text and "excluded" not in caplog.text


async def test_the_audit_rounds_money_to_four_places():
    rig = Rig(who=tenant(daily_budget_brl=3.123456), ledger=Ledger(spend=3.234567), policy=SOFT)
    await rig.allowed()
    assert rig.audits[0][3] == {"reason": "tenant_daily_budget", "ceiling": 3.1235, "spend": 3.2346,
                                "limit": 4.6852, "allowance": 1.5617}
    rig.ledger.spend = 9.123456
    await rig.refused()
    assert rig.audits[1][3] == {"reason": "tenant_daily_budget", "bound_exhausted": True,
                                "ceiling": 3.1235, "limit": 4.6852, "spend": 9.1235}


@pytest.mark.parametrize("kw", [
    {"on_ledger_failure": "allow"}, {"on_ledger_failure": True},
    {"on_ledger_failure": REFUSE, "on_identity_failure": "allow"},
    {"on_ledger_failure": REFUSE, "on_unknown_tenant": None},
    {"on_ledger_failure": REFUSE, "raise_store_errors": 1},
    {"on_ledger_failure": REFUSE, "without_contact_records": 1},
    {"on_ledger_failure": REFUSE, "lenient_records": "true"},
    {"on_ledger_failure": REFUSE, "zero_terms_mean_plan": 1},
    {"on_ledger_failure": REFUSE, "clamp_excluded_spend": 1},
    {"on_ledger_failure": REFUSE, "waived_limit_hides_ceiling": 1},
    {"on_ledger_failure": REFUSE, "degrade_multiple": INF},
    {"on_ledger_failure": REFUSE, "degrade_multiple": None},
    {"on_ledger_failure": REFUSE, "highest_degrade_multiple": NAN}],
    ids=lambda kw: "-".join(f"{k}={v}" for k, v in kw.items() if v is not REFUSE))
def test_an_option_is_armed_only_by_its_own_type(kw):
    with pytest.raises((TypeError, ValueError)):
        GuardPolicy(**kw)


def test_the_ledger_policy_has_no_default():
    with pytest.raises(TypeError, match="on_ledger_failure"):
        GuardPolicy()  # type: ignore[call-arg]
    with pytest.raises(AttributeError):
        GuardPolicy(on_ledger_failure=REFUSE).on_ledger_failure = ALLOW  # type: ignore[misc]
    with pytest.raises(TypeError, match="GuardPolicy"):
        BudgetGuard(tenants=None, identities=None, catalogue=CATALOGUE, plan_id_of=str,
                    is_expired=bool, period=str,
                    policy={"on_ledger_failure": ALLOW})  # type: ignore[arg-type]


def test_an_empty_decision_shares_nothing():
    first = BudgetDecision()
    first.plan_limits["k"] = 1
    first.warnings.append("w")
    assert (BudgetDecision().plan_limits, BudgetDecision().warnings) == ({}, [])


def test_an_exemption_is_a_set_of_ids():
    with pytest.raises(TypeError, match="exempt_tenants"):
        Rig(exempt_tenants="acme")


def test_the_reasons_are_values_a_deployment_may_store():
    assert [r.value for r in UnverifiedReason] == [
        "tenant_unknown", "store_unreadable", "terms_unreadable", "identity_unreadable",
        "ceiling_unreadable", "ledger_unreadable", "pending_unreadable"]
    assert [r.value for r in TokenCapReason] == ["tenant_daily_tokens", "identity_daily_tokens"]
    assert [p.value for p in OnFailure] == ["refuse", "allow"]
    assert set(AUDIT_ACTIONS) == {*BudgetReason, *TokenCapReason}
    assert len(set(AUDIT_ACTIONS.values())) == len(AUDIT_ACTIONS)
