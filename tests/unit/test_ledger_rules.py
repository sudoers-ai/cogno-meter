"""What the ledger refuses, and what it has to be told: checks, periods, rules."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from cogno_meter.ledger import (
    REFUSALS,
    STAGE_KEY_CONVERSATION,
    STAGE_KEY_PREFIX,
    LedgerRefused,
    LedgerRules,
    LedgerWriteError,
    StageRules,
    current_period,
    previous_period,
    strict_zone,
)
from cogno_meter.ledger import UsageEvent, checks

HUGE = 10 ** 5000                       # an int of thousands of digits: float() of it overflows


def refusal(call, *args, **kwargs) -> "tuple[str, str]":
    with pytest.raises(LedgerRefused) as caught:
        call(*args, **kwargs)
    return caught.value.code, caught.value.field


# ── numbers ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value, code", [
    (math.nan, "not_finite"), (math.inf, "not_finite"), (-math.inf, "not_finite"),
    (-1, "negative"), (-0.01, "negative"), (True, "not_a_number"), (False, "not_a_number"),
    ("7", "not_a_number"), (None, "not_a_number"), (10.5, "too_large"), (HUGE, "too_large"),
    (-HUGE, "negative"),
], ids=["nan", "inf", "minus-inf", "minus-one", "minus-cent", "true", "false", "text", "none",
        "over", "thousands-of-digits", "minus-thousands-of-digits"])
def test_a_number_that_is_no_amount_is_refused_by_name(value, code):
    assert refusal(checks.check_number, value, "cost", most=10) == (code, "cost")


@pytest.mark.parametrize("value", [0, 0.0, 10, 10.0, 0.000001])
def test_a_real_amount_passes(value):
    assert checks.check_number(value, "cost", most=10) is None


@pytest.mark.parametrize("value, code", [
    (1.0, "not_whole"), (0.5, "not_whole"), (math.nan, "not_finite"), (True, "not_a_number"),
    (-3, "negative"), (checks.MAX_COUNT + 1, "too_large"),
])
def test_a_count_is_a_whole_number(value, code):
    assert refusal(checks.check_count, value, "tokens_in") == (code, "tokens_in")
    assert checks.check_count(checks.MAX_COUNT, "tokens_in") is None


def test_what_counts_as_absurd_is_a_contract():
    """A wider cap lets a wrong amount in; a tighter one refuses a real bill."""
    assert (checks.MAX_COUNT, checks.MAX_TOTAL) == (2 ** 31 - 1, 2 ** 53)
    assert (checks.MAX_AMOUNT, checks.MAX_TOTAL_AMOUNT, checks.MAX_RATE) == (1e6, 1e12, 1e6)
    for hours in (-23, 0, 23):                  # the last instant exists in every time zone
        zone = timezone(timedelta(hours=hours))
        assert datetime.fromtimestamp(checks.MAX_INSTANT, zone).year == 9999
    with pytest.raises((ValueError, OverflowError)):
        datetime.fromtimestamp(checks.MAX_INSTANT + 2 * 86_400, timezone.utc)


def test_zero_is_an_amount_and_not_a_rate():
    assert refusal(checks.check_positive, 0, "rate", most=9) == ("not_positive", "rate")
    assert refusal(checks.check_positive, 0.0, "rate", most=9) == ("not_positive", "rate")
    assert checks.check_positive(0.1, "rate", most=9) is None


@pytest.mark.parametrize("value, code", [
    (math.nan, "not_finite"), (math.inf, "not_finite"), (True, "not_a_number"),
    ("0", "not_a_number"), (None, "not_a_number"),
])
def test_an_instant_is_finite_and_may_be_below_zero(value, code):
    assert refusal(checks.check_instant, value, "since") == (code, "since")
    assert checks.check_instant(-5.0, "since") is None
    assert checks.check_instant(HUGE, "since") is None


@pytest.mark.parametrize("check, code", [
    (checks.check_company, "company_missing"), (checks.check_period, "period_missing"),
], ids=["company", "period"])
def test_a_company_and_a_period_are_named(check, code):
    for blank in ("", "  \t", None, 7, b"florist"):
        assert refusal(check, blank)[0] == code
    assert check("florist-two") is None


def test_a_person_is_named_or_left_out():
    assert checks.check_identity(None) is None
    assert checks.check_identity("rosa") is None
    for blank in ("", " ", 0):
        assert refusal(checks.check_identity, blank) == ("identity_missing", "identity_id")


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, ""])
def test_a_switch_is_a_literal(value):
    assert refusal(checks.check_switch, value, "unchecked") == ("not_a_switch", "unchecked")


def test_a_set_of_names_is_not_one_name():
    assert checks.names(["b", "a", "b"], "stages") == frozenset({"a", "b"})
    for wrong in ("sweep", b"sweep", None, 3, ["a", None], [["a"]]):
        assert refusal(checks.names, wrong, "stages") == ("not_a_collection", "stages")


def test_text_may_be_blank_and_may_not_be_anything_else():
    assert checks.check_text("", "model") is None
    assert refusal(checks.check_text, None, "model") == ("not_text", "model")


# ── what an exception says ────────────────────────────────────────────────────────────────
def test_a_refusal_never_repeats_the_value():
    with pytest.raises(LedgerRefused) as caught:
        checks.check_number("secret-9911", "cost", most=1)
    assert "secret" not in str(caught.value) + repr(caught.value)
    assert str(caught.value) == "cost: it is not a number"
    assert isinstance(caught.value, ValueError)
    assert caught.value.code in REFUSALS


def test_a_failed_write_says_what_is_already_written_and_names_no_company():
    lost = (UsageEvent("florist-two", "2031-05", "answer", "m1", "llm", 1, 2, 3),) * 4
    err = LedgerWriteError(failed="rows", totals_written=(("florist-two", "2031-05"),), rows=lost,
                           error_class="TimeoutError", repeatable=True)
    assert not err.nothing_written and err.repeatable
    assert (err.rows, err.rows_missing) == (lost, 4)
    assert str(err) == ("the rows write failed (TimeoutError): 1 period total(s) had already "
                        "advanced and 4 fine row(s) were not written")
    assert LedgerWriteError(failed="totals", totals_written=(), rows=(), error_class="OSError",
                            repeatable=False).nothing_written


# ── periods ───────────────────────────────────────────────────────────────────────────────
WEST = timezone(timedelta(hours=-4))


def test_a_period_is_a_month_in_utc():
    late = datetime(2031, 5, 31, 21, 30, tzinfo=WEST)          # already June in UTC
    assert current_period(now=late) == "2031-06"
    assert previous_period(now=late) == "2031-05"
    assert previous_period(now=datetime(2031, 1, 15, tzinfo=timezone.utc)) == "2030-12"


def test_an_instant_with_no_zone_has_no_period():
    for period in (current_period, previous_period):
        assert refusal(period, now=datetime(2031, 5, 31)) == ("naive_time", "now")


def test_with_no_instant_it_is_the_clock_in_utc():
    before = datetime.now(timezone.utc)
    got = current_period(), previous_period()
    after = datetime.now(timezone.utc)
    assert got[0] in {before.strftime("%Y-%m"), after.strftime("%Y-%m")}
    assert got[1] < got[0]


# ── stage rules ───────────────────────────────────────────────────────────────────────────
STAGES = StageRules(maintenance={"night_sweep"}, system={"speech", "review_pick"},
                    conversation={"answer"}, conversation_prefixes=("review_", "hand:"))


def test_the_ledger_assumes_no_stage_names():
    bare = StageRules()
    assert not bare.maintenance and not bare.is_conversation("answer") and not bare.is_turn("")


@pytest.mark.parametrize("stage, conversation, turn", [
    ("answer", True, True), ("review_tone", True, True), ("hand:oven", True, True),
    ("review_pick", True, False), ("speech", False, False), ("other", False, False),
    ("", False, False), (None, False, False),
])
def test_what_a_stage_is(stage, conversation, turn):
    assert STAGES.is_conversation(stage) is conversation
    assert STAGES.is_turn(stage) is turn


def test_a_row_with_no_persona_opens_by_stage():
    assert STAGES.persona_key("host", "speech") == "host"
    assert STAGES.persona_key("", "answer") == STAGE_KEY_CONVERSATION == "\x1fconv"
    assert STAGES.persona_key("", "review_pick") == STAGE_KEY_PREFIX + "review_pick"
    assert STAGES.persona_key("", None) == STAGE_KEY_PREFIX


@pytest.mark.parametrize("field", ["maintenance", "system", "conversation"])
def test_one_name_given_as_a_set_of_stages_is_refused(field):
    assert refusal(StageRules, **{field: "night_sweep"}) == ("not_a_collection", field)


@pytest.mark.parametrize("given", [["hand:"], {"hand:"}, ("hand:",)], ids=["list", "set", "tuple"])
def test_prefixes_come_in_any_collection(given):
    assert StageRules(conversation_prefixes=given).is_conversation("hand:oven")


def test_a_blank_prefix_would_make_every_stage_a_conversation():
    assert refusal(StageRules, conversation_prefixes=("",)) == (
        "prefix_missing", "conversation_prefixes")
    assert refusal(StageRules, conversation_prefixes="hand:") == (
        "not_a_collection", "conversation_prefixes")


# ── ledger rules ──────────────────────────────────────────────────────────────────────────
def test_the_rate_for_a_row_without_one_is_required_and_real():
    with pytest.raises(TypeError):
        LedgerRules()                                                      # type: ignore[call-arg]
    for bad in (0, -5.0, math.nan, math.inf, True, "5", None, 10 ** 9):
        assert refusal(LedgerRules, unstamped_rate=bad)[1] == "unstamped_rate"
    # Not even the switch that takes amounts as they are can leave the ledger without a rate.
    assert refusal(LedgerRules, unstamped_rate=math.nan, unchecked=True)[0] == "not_finite"


@pytest.mark.parametrize("switch", ["unchecked", "unknown_modality_is_free"])
def test_the_dangerous_rules_are_off_and_armed_only_by_true(switch):
    assert getattr(LedgerRules(unstamped_rate=4), switch) is False
    assert getattr(LedgerRules(unstamped_rate=4, **{switch: True}), switch) is True
    for almost in ("false", "true", 1, 0, None):
        assert refusal(LedgerRules, unstamped_rate=4, **{switch: almost}) == (
            "not_a_switch", switch)


def test_free_modalities_is_a_set_of_names():
    assert LedgerRules(unstamped_rate=4, free_modalities=["Ping"]).free_modalities == {"ping"}
    assert refusal(LedgerRules, unstamped_rate=4, free_modalities="ping") == (
        "not_a_collection", "free_modalities")


def test_a_time_zone_is_known_or_refused():
    assert strict_zone("UTC") is timezone.utc
    noon = datetime(2031, 1, 1, 12, tzinfo=timezone.utc)
    assert noon.astimezone(strict_zone("Asia/Tokyo")).hour == 21
    for wrong in ("Asia/Tokio", "", "../../etc/passwd", None):
        assert refusal(strict_zone, wrong) == ("unknown_time_zone", "tz_name")
