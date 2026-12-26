"""The four daily ceilings and the second limit: pure, resolved at every read."""

import pytest
from guard_catalogue import CANOPY, GROVE, SEED, SKY, plan

from cogno_meter import BudgetReason
from cogno_meter.guard._numbers import UnreadableValue
from cogno_meter.guard.ceilings import (DailyCap, DegradeBound, TokenCapReason, degrade_bound,
                                        degrade_multiple, effective_daily_caps)

NAN, INF = float("nan"), float("inf")


def caps(plan, own=None, contact=None, **kw):
    return effective_daily_caps(plan, {} if own is None else {"daily_budget_brl": own},
                                {} if contact is None else {"daily_budget_brl": contact}, **kw)


def test_a_new_tenant_is_born_with_the_plan_ceilings():
    got = caps(SEED)
    assert (got.tenant_brl, got.identity_brl) == (DailyCap(4.0, "plan"), DailyCap(0.3, "plan"))
    assert (got.tenant_tokens, got.identity_tokens) == (DailyCap(150_000.0, "plan"),
                                                        DailyCap(90_000.0, "plan"))


def test_a_plan_without_ceilings_has_none_and_an_own_value_stands_alone():
    got = caps(SKY, own=9.0, contact=2.0)
    assert (got.tenant_brl, got.identity_brl) == (DailyCap(9.0, "tenant"), DailyCap(2.0, "identity"))
    assert got.tenant_tokens.value is None and got.identity_tokens.value is None
    assert caps(SKY).tenant_brl.value is None


def test_the_token_ceilings_follow_the_contract_quota():
    got = caps(GROVE, monthly_token_limit=4_000_000)
    assert (got.tenant_tokens.value, got.identity_tokens.value) == (1_000_000.0, 240_000.0)
    assert got.tenant_brl.value == 12.0


def test_where_the_plan_lets_it_the_own_value_wins_above_and_below():
    assert caps(GROVE, own=33.0).tenant_brl == DailyCap(33.0, "tenant")
    assert caps(GROVE, own=2.0).tenant_brl == DailyCap(2.0, "tenant")
    assert caps(CANOPY, contact=6.0).identity_brl == DailyCap(6.0, "identity")


def test_a_fixed_ceiling_is_only_lowered():
    assert caps(SEED, own=33.0).tenant_brl == DailyCap(4.0, "plan")
    assert caps(SEED, own=2.0).tenant_brl == DailyCap(2.0, "tenant")
    assert caps(SEED, own=4.0).tenant_brl == DailyCap(4.0, "tenant")
    assert caps(GROVE, contact=6.0).identity_brl == DailyCap(0.8, "plan")
    assert caps(GROVE, contact=0.2).identity_brl == DailyCap(0.2, "identity")


def test_zero_and_none_are_not_set():
    for own in (0, 0.0):
        assert caps(CANOPY, own=own, contact=own).as_public() == caps(CANOPY).as_public()
    assert effective_daily_caps(CANOPY, None, None).as_public() == caps(CANOPY).as_public()


@pytest.mark.parametrize("bad", [NAN, INF, -INF, -2.0, True, False, "9", "abc"],
                         ids=["nan", "inf", "minus-inf", "negative", "true", "false", "digits", "text"])
@pytest.mark.parametrize("plan", [SEED, SKY], ids=["with-floor", "no-floor"])
def test_an_unusable_own_value_raises_and_never_reads_as_no_ceiling(plan, bad):
    with pytest.raises(UnreadableValue, match="tenant daily budget"):
        caps(plan, own=bad)
    with pytest.raises(UnreadableValue, match="contact daily budget"):
        caps(plan, contact=bad)
    with pytest.raises(UnreadableValue):
        caps(plan, own=bad, platform_owned=True)


def test_a_record_that_is_not_a_mapping_raises():
    with pytest.raises(UnreadableValue, match="tenant"):
        effective_daily_caps(SEED, ["daily_budget_brl"], {})
    with pytest.raises(UnreadableValue, match="contact"):
        effective_daily_caps(SEED, {}, "daily_budget_brl")


def test_the_lenient_reading_is_an_option():
    assert caps(SKY, own="9", lenient=True).tenant_brl == DailyCap(9.0, "tenant")
    assert caps(SEED, own="abc", contact=-1, lenient=True).as_public() == caps(SEED).as_public()
    assert effective_daily_caps(SEED, [1], "x", lenient=True).as_public() == caps(SEED).as_public()
    for bad in (NAN, INF):
        with pytest.raises(UnreadableValue):
            caps(SKY, own=bad, lenient=True)


def test_a_platform_tenant_keeps_only_its_own_value():
    got = caps(SEED, own=33.0, platform_owned=True)
    assert got.tenant_brl == DailyCap(33.0, "tenant") and got.tenant_brl.fixed is False
    assert got.identity_brl.value is None and got.identity_brl.fixed is False
    assert got.tenant_tokens == got.identity_tokens == DailyCap(None, "plan")
    assert got.tenant_tokens.fixed is False


@pytest.mark.parametrize("flag", [1, "true", None])
def test_only_the_literal_true_drops_the_plan_ceilings(flag):
    assert caps(SEED, platform_owned=flag).as_public() == caps(SEED).as_public()


def test_the_public_shape_is_the_same_resolution():
    assert caps(GROVE, contact=6.0).as_public() == {
        "tenant_brl": {"value": 12.0, "origin": "plan", "fixed": False},
        "identity_brl": {"value": 0.8, "origin": "plan", "fixed": True},
        "tenant_tokens": {"value": 500_000.0, "origin": "plan", "fixed": True},
        "identity_tokens": {"value": 120_000.0, "origin": "plan", "fixed": True}}
    assert caps(SKY).tenant_tokens.fixed is False
    assert DailyCap(3.0, "plan", True) == DailyCap(3.0, "plan", False)


# ── the second limit ──────────────────────────────────────────────────────────────────────────


def bound(spend, multiple, ceiling=10.0):
    return DegradeBound(reason="r", ceiling=ceiling, spend=spend, multiple=multiple)


def test_the_bound_is_the_ceiling_times_the_multiple():
    got = bound(14.0, 1.5)
    assert (got.limit, got.allowance, got.exhausted) == (15.0, 5.0, False)
    assert bound(15.0, 1.5).exhausted and bound(15.1, 1.5).exhausted


@pytest.mark.parametrize("multiple", [1.0, 0.0, 0.5, -3.0, NAN, INF, -INF, True, "4", None, 1e308],
                         ids=["one", "zero", "half", "negative", "nan", "inf", "minus-inf", "bool",
                              "text", "none", "overflow"])
def test_a_multiple_that_grants_nothing_is_the_hard_stop(multiple):
    got = bound(10.0, multiple, ceiling=10.0)
    assert (got.limit, got.allowance, got.exhausted) == (10.0, 0.0, True)


def test_a_spend_that_is_not_a_number_is_exhausted():
    assert bound(NAN, 3.0).exhausted and bound(INF, 3.0).exhausted


def multiple(value, **kw):
    return degrade_multiple({"budget_degrade_multiple": value}, **kw)


def test_a_tenant_setting_can_only_be_stricter_unless_the_deployment_allows_more():
    assert degrade_multiple({}) == degrade_multiple(None) == degrade_multiple("x") == 1.0
    assert degrade_multiple({}, default=1.6) == multiple(None, default=1.6) == 1.6
    assert multiple(1.2, default=1.6) == 1.2 and multiple(0, default=1.6) == 0.0
    assert multiple(4, default=1.6) == 1.6
    assert multiple(4, default=1.6, highest=3) == 3.0 and multiple(2, default=1.6, highest=3) == 2.0


@pytest.mark.parametrize("bad", [NAN, INF, -INF, -2, True, "3", "abc", [1]],
                         ids=["nan", "inf", "minus-inf", "negative", "bool", "digits", "text", "list"])
def test_an_unusable_setting_is_the_hard_stop_not_the_default(bad):
    assert multiple(bad, default=1.6, highest=9.0) == 1.0


def test_the_lenient_multiple_reads_text_and_ignores_the_rest():
    kw = {"default": 1.6, "highest": 9.0, "lenient": True}
    assert multiple("3", **kw) == 3.0
    assert multiple("abc", **kw) == multiple(True, **kw) == 1.6
    assert multiple(INF, **kw) == multiple(NAN, **kw) == 1.0


def test_a_damaged_limit_of_the_limit_grants_nothing():
    for bad in (NAN, INF, "9"):
        assert multiple(4, default=1.6, highest=bad) == 1.0
        assert multiple(4, default=bad) == 1.0
    assert degrade_multiple({}, default=None) == 1.0


def test_only_the_tenant_money_ceiling_has_a_second_limit():
    numbers = {BudgetReason.TENANT_DAILY: (10.0, 12.0), BudgetReason.IDENTITY_DAILY: (1.0, 3.0)}
    got = degrade_bound(BudgetReason.TENANT_DAILY, numbers, multiple=1.5)
    assert (got.reason, got.ceiling, got.spend, got.multiple) == ("tenant_daily_budget", 10.0, 12.0, 1.5)
    for reason in (BudgetReason.IDENTITY_DAILY, BudgetReason.MONTHLY_TOKENS,
                   TokenCapReason.TENANT_DAILY_TOKENS):
        assert degrade_bound(reason, numbers, multiple=1.5) is None


@pytest.mark.parametrize("numbers", [{}, {BudgetReason.TENANT_DAILY: (None, 1.0)},
                                     {BudgetReason.TENANT_DAILY: (0.0, 1.0)},
                                     {BudgetReason.TENANT_DAILY: (NAN, 1.0)}],
                         ids=["missing", "none", "zero", "nan"])
def test_without_its_own_numbers_a_limit_does_not_soften(numbers):
    assert degrade_bound(BudgetReason.TENANT_DAILY, numbers, multiple=1.5) is None


def test_an_own_value_binds_on_a_fixed_plan_that_has_no_ceiling():
    free = plan(daily_budget_brl=0.0, identity_daily_budget_brl=0.0)
    got = caps(free, own=5.0, contact=2.0)
    assert (got.tenant_brl.value, got.identity_brl.value) == (5.0, 2.0)


def test_a_ceiling_below_one_has_a_second_limit_too():
    bound = degrade_bound(BudgetReason.TENANT_DAILY, {BudgetReason.TENANT_DAILY: (0.5, 0.6)},
                          multiple=1.5)
    assert bound is not None and bound.limit == 0.75 and not bound.exhausted


def test_fixed_is_display_data_and_is_off_unless_stated():
    assert DailyCap(1.0, "plan").fixed is False
    assert DailyCap(1.0, "plan") == DailyCap(1.0, "plan", True)


def test_a_resolved_ceiling_cannot_be_edited():
    got = caps(SEED)
    for record, name in ((got, "tenant_brl"), (got.tenant_brl, "value"),
                         (DegradeBound("x", 1.0, 1.0, 1.0), "spend")):
        with pytest.raises(AttributeError):
            setattr(record, name, None)
