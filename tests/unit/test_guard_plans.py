"""Plan definitions, the catalogue lookup and the premium predicate."""

import dataclasses
from types import SimpleNamespace

import pytest
from guard_catalogue import CANOPY, CATALOGUE, GROVE, SEED, SKY, plan

from cogno_meter import Plan
from cogno_meter.guard.plans import (PlanCatalogue, PlanDefinition, is_premium_subscription,
                                     runtime_limits, token_cap)

NAN, INF = float("nan"), float("inf")


def test_the_token_share_is_rounded_down_and_lifted_to_its_floor():
    assert token_cap(0.29, 1_001) == 290
    assert token_cap(0.04, 600_000, floor=90_000) == 90_000
    assert token_cap(0.5, 600_000, floor=90_000) == 300_000


def test_a_floor_never_creates_a_ceiling_and_a_tiny_share_is_still_one():
    assert token_cap(0, 600_000, floor=90_000) is None
    assert token_cap(0.1, 4) == 1            # 0 would read as "no ceiling"


@pytest.mark.parametrize("pct, quota, floor", [
    (NAN, 100, 0), (INF, 100, 0), (-0.1, 100, 0), (True, 100, 0), ("0.2", 100, 0), (None, 100, 0),
    (0.2, 0, 0), (0.2, -5, 0), (0.2, None, 0), (0.2, NAN, 0), (0.2, "100", 0), (0.2, 100, None),
    (0.2, 100, -1)])
def test_a_share_without_an_answer_raises_instead_of_answering_no_ceiling(pct, quota, floor):
    with pytest.raises(ValueError):
        token_cap(pct, quota, floor=floor)


def test_the_daily_token_ceilings_follow_the_contract_quota():
    assert (SEED.daily_token_cap(), SEED.identity_daily_token_cap()) == (150_000, 90_000)
    assert (GROVE.daily_token_cap(), GROVE.identity_daily_token_cap()) == (500_000, 120_000)
    assert GROVE.daily_token_cap(4_000_000) == 1_000_000
    assert GROVE.identity_daily_token_cap(4_000_000) == 240_000
    assert GROVE.daily_token_cap(0) == GROVE.daily_token_cap(None) == 500_000
    assert GROVE.identity_daily_token_cap(0) == 120_000
    assert SKY.daily_token_cap() is None and SKY.identity_daily_token_cap() is None


COUNTS = ["monthly_token_limit", "max_identities", "max_fc_steps", "max_fc_tokens",
          "max_mcp_iterations", "max_self_corrections", "max_agent_documents",
          "identity_daily_token_floor"]
AMOUNTS = ["price_brl", "overage_price", "daily_budget_brl", "identity_daily_budget_brl",
           "daily_token_cap_pct", "identity_daily_token_cap_pct", "own_key_overage_factor"]
FLAGS = [f.name for f in dataclasses.fields(PlanDefinition) if str(f.type) == "bool"]


@pytest.mark.parametrize("name", COUNTS + AMOUNTS)
@pytest.mark.parametrize("bad", [NAN, INF, -1, True, "4", None],
                         ids=["nan", "inf", "negative", "bool", "text", "none"])
def test_a_plan_with_a_damaged_number_does_not_exist(name, bad):
    with pytest.raises(ValueError, match=name):
        plan(**{name: bad})


@pytest.mark.parametrize("name", COUNTS)
def test_a_count_is_an_int(name):
    with pytest.raises(ValueError, match=name):
        plan(**{name: 3.0})


@pytest.mark.parametrize("name", FLAGS)
def test_a_flag_is_a_literal_boolean(name):
    for bad in (1, "false", None):
        with pytest.raises(TypeError, match=name):
            plan(**{name: bad})


def test_every_flag_is_covered():
    assert len(FLAGS) == 12


@pytest.mark.parametrize("name", ["daily_token_cap_pct", "identity_daily_token_cap_pct",
                                  "own_key_overage_factor"])
def test_a_share_cannot_pass_one(name):
    assert getattr(plan(**{name: 1.0}), name) == 1.0
    with pytest.raises(ValueError, match=name):
        plan(**{name: 1.01})


def test_a_token_share_needs_a_quota():
    for name in ("daily_token_cap_pct", "identity_daily_token_cap_pct"):
        other = {"daily_token_cap_pct": 0.0, "identity_daily_token_cap_pct": 0.0, name: 0.1}
        with pytest.raises(ValueError, match="quota"):
            plan(monthly_token_limit=0, **other)
    assert plan(monthly_token_limit=0, daily_token_cap_pct=0.0,
                identity_daily_token_cap_pct=0.0).daily_token_cap() is None


@pytest.mark.parametrize("name", ["daily_budget_brl", "identity_daily_budget_brl",
                                  "daily_token_cap_pct", "identity_daily_token_cap_pct",
                                  "daily_caps_fixed", "identity_daily_caps_fixed"])
def test_a_plan_cannot_leave_a_ceiling_unsaid(name):
    fields = {f.name: getattr(SEED, f.name) for f in dataclasses.fields(SEED) if f.name != name}
    with pytest.raises(TypeError, match=name):
        PlanDefinition(**fields)


def test_what_a_plan_omits_is_the_strict_reading():
    assert (SEED.max_self_corrections, SEED.allow_escalation) == (1, False)
    assert SEED.own_key_overage_factor == 1.0
    bare = {f.name: getattr(SEED, f.name) for f in dataclasses.fields(SEED)
            if f.default is dataclasses.MISSING}
    assert PlanDefinition(**bare).identity_daily_token_floor == 0


def test_the_billing_view_carries_the_plan_terms():
    assert GROVE.as_meter_plan() == Plan(name="Grove", monthly_token_limit=2_000_000,
                                         overage_price=3.2, base_price=45.0)


def test_the_public_dict_is_the_whole_plan():
    public = CANOPY.to_public_dict()
    assert public == {
        "id": "canopy", "label": "Canopy", "price_brl": 380.0, "monthly_token_limit": 8_000_000,
        "overage_price": 2.9, "overage_tenant_factor": 1.0, "max_identities": 7, "is_premium": True,
        "daily_caps": {"tenant_brl": 60.0, "identity_brl": 1.5, "tenant_tokens": 2_000_000,
                       "identity_tokens": 480_000, "tenant_fixed": False, "identity_fixed": False},
        "features": {"multi_persona": False, "cron_jobs": False, "audio_cloud_voices": False,
                     "custom_smtp": False, "custom_models": False, "human_handoff": False,
                     "proactive_chat": False, "groups": False, "escalation": True}}


@pytest.mark.parametrize("flag, feature", [
    ("is_multi_persona", "multi_persona"), ("has_cron_jobs", "cron_jobs"),
    ("has_cloud_audio", "audio_cloud_voices"), ("has_custom_smtp", "custom_smtp"),
    ("has_custom_models", "custom_models"), ("has_human_handoff", "human_handoff"),
    ("has_proactive_chat", "proactive_chat"), ("has_groups", "groups"),
    ("allow_escalation", "escalation")])
def test_each_public_feature_reads_its_own_flag(flag, feature):
    features = plan(**{flag: True}).to_public_dict()["features"]
    assert [k for k, v in features.items() if v] == [feature]


def test_the_runtime_limits_travel_verbatim():
    limits = runtime_limits(plan(max_self_corrections=2, allow_escalation=True))
    assert limits == {"max_fc_steps": 6, "max_fc_tokens": 22_000, "max_self_corrections": 2,
                      "max_mcp_iterations": 2, "allow_escalation": True, "plan_id": "seed"}


def test_an_unknown_plan_is_held_to_the_declared_fallback():
    assert CATALOGUE.get(" Grove ") is GROVE
    for unknown in ("grov", "", None, 5):
        assert CATALOGUE.get(unknown) is SEED
    assert CATALOGUE.fallback is SEED


def test_a_catalogue_names_each_plan_once_and_a_real_fallback():
    with pytest.raises(ValueError, match="fallback_id"):
        PlanCatalogue({"seed": SEED}, fallback_id="grove")
    for plans in ({"grove": SEED}, {"": plan("")}, {"seed": SEED, "SEED": SEED}):
        with pytest.raises(ValueError, match="once"):
            PlanCatalogue(plans, fallback_id="seed")
    with pytest.raises(TypeError):
        PlanCatalogue({"seed": SEED})  # type: ignore[call-arg]


def _sub(plan_id, status="active"):
    return SimpleNamespace(plan_id=plan_id, status=status)


def test_premium_ignores_case_on_both_sides():
    assert CATALOGUE.premium_ids == {"canopy", "sky"}
    assert is_premium_subscription(_sub(" Canopy"), premium_plan_ids=frozenset({"CANOPY"}))
    assert not is_premium_subscription(_sub("grove"), premium_plan_ids=CATALOGUE.premium_ids)


def test_premium_needs_a_live_status():
    ids = CATALOGUE.premium_ids
    assert not is_premium_subscription(None, premium_plan_ids=ids)
    assert not is_premium_subscription(_sub("canopy", "past_due"), premium_plan_ids=ids)
    assert is_premium_subscription(_sub("canopy", "past_due"), premium_plan_ids=ids,
                                   statuses=frozenset({"active", "past_due"}))
    assert not is_premium_subscription(SimpleNamespace(plan_id="canopy"), premium_plan_ids=ids)


def test_no_plan_is_never_premium():
    for nameless in ("", None, "  "):
        assert not is_premium_subscription(_sub(nameless), premium_plan_ids=frozenset({"", "sky"}))


def test_a_bare_string_is_not_a_set_of_plans_or_statuses():
    with pytest.raises(TypeError, match="premium_plan_ids"):
        is_premium_subscription(_sub("canopy"), premium_plan_ids="canopy")
    with pytest.raises(TypeError, match="statuses"):
        is_premium_subscription(_sub("canopy", ""), premium_plan_ids=frozenset({"canopy"}),
                                statuses="active")


def test_a_plan_is_frozen_and_built_by_name():
    with pytest.raises(AttributeError):
        SEED.daily_budget_brl = 0.0  # type: ignore[misc]
    with pytest.raises(TypeError, match="positional"):
        PlanDefinition(*vars(SEED).values())  # type: ignore[misc]


def test_premium_answers_a_boolean_and_a_plan_document_limit_is_the_deployment_one():
    assert is_premium_subscription(None, premium_plan_ids=frozenset({"x"})) is False
    assert SEED.max_agent_documents == 0
