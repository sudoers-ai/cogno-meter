"""One customer's financial profile: the split, the dates, and who is not a customer."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from cogno_meter.ledger import (
    ACQUISITION_DATED,
    ACQUISITION_UNDATED,
    VALID_ACQUISITION_STATUS,
    IdentitySpend,
    LedgerRefused,
    StageSpend,
    acquisition_status,
    build_financial_profile,
    days_engaged,
    is_excluded_identity,
    parse_onboarded_at,
)

AT = datetime(2031, 5, 10, 12, tzinfo=timezone.utc)
SPEND = IdentitySpend(
    tenant_id="bakery-one", identity_id="rosa", sessions=3, tokens_in=70, tokens_out=30, tokens=100,
    cost_brl=1.0000004, acquisition_cost_brl=0.1 + 0.2, acquisition_tokens=40,
    maintenance_cost_brl=0.7000004, acquisition_complete=True, first_at=AT - timedelta(days=2),
    last_at=AT, by_stage=(StageSpend("answer", 60, 0.12345649), StageSpend("speech", 40, 0.5)))


def test_the_profile_is_the_summary_at_six_decimals():
    got = build_financial_profile(SPEND, onboarded_at=AT, registered=True, excludes=["staff:*"])
    assert got.as_dict() == {
        "identity_id": "rosa", "registered": True,
        "acquisition": {"cost_brl": 0.3, "tokens": 40, "complete": True, "status": "dated",
                        "onboarded_at": "2031-05-10T12:00:00+00:00",
                        "first_interaction_at": "2031-05-08T12:00:00+00:00"},
        "relationship": {"maintenance_cost_brl": 0.7, "sessions": 3, "days_engaged": 3,
                         "avg_cost_per_session_brl": 0.333333,
                         "last_interaction_at": "2031-05-10T12:00:00+00:00"},
        "total": {"cost_brl": 1.0, "tokens_in": 70, "tokens_out": 30, "tokens": 100},
        "by_stage": [{"stage": "answer", "tokens": 60, "cost_brl": 0.123456},
                     {"stage": "speech", "tokens": 40, "cost_brl": 0.5}],
        "excludes": ["staff:*"]}
    json.dumps(got.as_dict(), allow_nan=False)


def test_somebody_with_no_rows_is_zeros_and_nulls():
    nobody = IdentitySpend("bakery-one", "new", 0, 0, 0, 0, 0, 0, 0, 0.0, False, None, None, ())
    got = build_financial_profile(nobody, onboarded_at=None, registered=False, excludes=())
    assert got.registered is False
    assert (got.acquisition.status, got.acquisition.onboarded_at) == ("undated", None)
    assert (got.relationship.avg_cost_per_session_brl, got.relationship.days_engaged) == (0.0, 0)
    assert got.relationship.last_interaction_at is None


def test_whether_the_directory_holds_them_is_not_assumed():
    with pytest.raises(TypeError, match="registered"):
        build_financial_profile(SPEND, onboarded_at=AT, excludes=())


@pytest.mark.parametrize("column", ["cost_brl", "acquisition_cost_brl", "maintenance_cost_brl"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -0.5], ids=["nan", "inf", "negative"])
def test_a_figure_that_is_no_amount_is_not_shown(column, value):
    spoiled = replace(SPEND, **{column: value})
    with pytest.raises(LedgerRefused) as caught:
        build_financial_profile(spoiled, onboarded_at=AT, registered=True, excludes=())
    assert caught.value.field == column
    build_financial_profile(spoiled, onboarded_at=AT, registered=True, excludes=(), unchecked=True)
    stage = replace(SPEND, by_stage=(StageSpend("answer", 1, value),))
    with pytest.raises(LedgerRefused):
        build_financial_profile(stage, onboarded_at=AT, registered=True, excludes=())


def test_showing_any_figure_is_asked_for_literally():
    with pytest.raises(LedgerRefused) as caught:
        build_financial_profile(SPEND, onboarded_at=AT, registered=True, excludes=(), unchecked="no")
    assert (caught.value.code, caught.value.field) == ("not_a_switch", "unchecked")


def test_there_are_two_answers_and_neither_is_in_progress():
    assert acquisition_status(AT) == ACQUISITION_DATED
    assert acquisition_status(None) == ACQUISITION_UNDATED
    assert VALID_ACQUISITION_STATUS == (ACQUISITION_DATED, ACQUISITION_UNDATED)


# ── who is not a customer ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("identity, excluded", [
    ("staff:rosa", True), ("staff:", True), (" staff:x ", True), ("till", True), ("till-2", False),
    ("rosa", False), ("staff", False), ("", False), ("  ", False), (None, False)])
def test_a_bucket_of_the_ledger_is_not_a_customer(identity, excluded):
    assert is_excluded_identity(identity, ("staff:*", "till")) is excluded
    assert is_excluded_identity(identity, ()) is False


def test_nobody_is_not_on_any_list():
    assert is_excluded_identity("", ("", "*")) is False


def test_the_list_is_a_list():
    for ask in (lambda: is_excluded_identity("rosa", "staff:*"),
                lambda: build_financial_profile(SPEND, onboarded_at=AT, registered=True,
                                                excludes="staff:*")):
        with pytest.raises(LedgerRefused) as caught:
            ask()
        assert caught.value.code == "not_a_collection"


# ── the date ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw, instant", [
    ("2031-05-10T12:00:00+00:00", AT), ("2031-05-10T12:00:00", AT),
    ("2031-05-10T09:00:00-03:00", AT), (AT, AT), (None, None), ("", None)])
def test_the_date_is_read_in_utc(raw, instant, caplog):
    got = parse_onboarded_at({"joined": raw}, key="joined")
    assert got == instant and (got is None or got.utcoffset() == timedelta(0))
    assert parse_onboarded_at({"other": raw}, key="joined") is None
    assert parse_onboarded_at(None, key="joined") is None
    assert not caplog.records


@pytest.mark.parametrize("raw", ["last tuesday", "2031-13-01", 12, "0001-01-01T00:00:00+05:00"])
def test_a_date_that_cannot_be_read_is_absent_and_is_told(raw, caplog):
    ask = dict(key="joined", identity_id="+000 rosa")
    assert parse_onboarded_at({"joined": raw}, **ask) is None
    assert parse_onboarded_at({"joined": raw}, digest=lambda who: f"d{len(who)}", **ask) is None
    assert caplog.messages == ["event=entry_date_unreadable identity=-",
                               "event=entry_date_unreadable identity=d9"]


def test_days_are_counted_in_utc_and_both_ends_count():
    late = datetime(2031, 5, 10, 23, 30, tzinfo=timezone(timedelta(hours=-3)))     # the 11th
    assert days_engaged(AT, AT) == 1
    assert days_engaged(AT, late) == 2
    assert days_engaged(late, AT) == 1
    assert days_engaged(None, AT) == days_engaged(AT, None) == 0
