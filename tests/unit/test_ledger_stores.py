"""The two shapes of the ledger, in memory: what a write needs, and what each read adds up."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone

import pytest

from cogno_meter.ledger import (
    InMemoryUsageEventStore,
    InMemoryUsageStore,
    LedgerRefused,
    LedgerRules,
    RoomRules,
    StageRules,
    StageSpend,
    UsageEntry,
    UsageEvent,
    UsageEventStore,
    UsageStore,
    aware,
    like_prefix_pattern,
    maintenance_exclusion_sql,
)

NOW = 1_936_000_000.0
MONTH = "2031-05"
# A room's session here reads "<company>/room/<room>/<person>".
ROOMS = RoomRules(is_room_line=lambda sid, company: sid.startswith(f"{company}/room/"),
                  room_of=lambda sid: sid.split("/")[2] if "/room/" in sid else None)
RULES = LedgerRules(unstamped_rate=4.0, rooms=ROOMS,
                    stages=StageRules(maintenance={"night_sweep"}, conversation={"answer"}))
AS_GIVEN = LedgerRules(unstamped_rate=4.0, rooms=ROOMS, unchecked=True)


def row(**changes) -> UsageEvent:
    base = dict(tenant_id="bakery-one", period=MONTH, stage="answer", model="m1", modality="llm",
                tokens_in=8, tokens_out=2, total_tokens=10, provider_cost_usd=1.0,
                identity_id="rosa", session_id="s1", created_at=NOW - 60, fx_usd_brl=5.0)
    return UsageEvent(**{**base, **changes})


async def ledger(*rows, rules=RULES) -> InMemoryUsageEventStore:
    store = InMemoryUsageEventStore(rules, clock=lambda: NOW)
    await store.record_many(list(rows))
    return store


async def refused(awaitable) -> "tuple[str, str]":
    with pytest.raises(LedgerRefused) as caught:
        await awaitable
    return caught.value.code, caught.value.field


# ── the totals ────────────────────────────────────────────────────────────────────────────
async def test_totals_add_up_by_company_and_period():
    store = InMemoryUsageStore()
    assert isinstance(store, UsageStore)
    for scope, period, n in (("bakery-one", MONTH, 5), ("bakery-one", MONTH, 7),
                             ("bakery-one", "2031-06", 11), ("florist-two", MONTH, 13)):
        await store.add(scope, period, billable_tokens=n, provider_cost_usd=n / 10,
                        provider_cost_brl=n / 2)
    assert await store.total("bakery-one", MONTH) == 12
    assert await store.provider_cost_usd("bakery-one", MONTH) == pytest.approx(1.2)
    assert await store.provider_cost_brl("bakery-one", MONTH) == 6.0
    assert await store.total("florist-two", MONTH) == 13
    for read in (store.total, store.provider_cost_usd, store.provider_cost_brl):
        assert await read("florist-two", "2031-06") == 0


async def test_a_period_is_claimed_once_until_it_is_given_back():
    store = InMemoryUsageStore()
    await store.add("bakery-one", MONTH, billable_tokens=5, provider_cost_usd=0.0)
    assert await store.provider_cost_brl("bakery-one", MONTH) == 0.0
    assert [await store.claim_overage_billing("bakery-one", MONTH) for _ in range(3)] == [
        True, False, False]
    assert await store.claim_overage_billing("florist-two", MONTH) is True
    await store.release_overage_billing("bakery-one", MONTH)
    await store.release_overage_billing("nobody", MONTH)                   # nothing to give back
    assert await store.claim_overage_billing("bakery-one", MONTH) is True
    assert await store.total("bakery-one", MONTH) == 5


@pytest.mark.parametrize("wrong, field", [
    ({"billable_tokens": -1}, "billable_tokens"), ({"billable_tokens": True}, "billable_tokens"),
    ({"billable_tokens": 2 ** 53 + 1}, "billable_tokens"),
    ({"provider_cost_usd": math.nan}, "provider_cost_usd"),
    ({"provider_cost_brl": math.inf}, "provider_cost_brl"),
    ({"scope": ""}, "scope"), ({"period": " "}, "period")],
    ids=["negative", "true", "huge", "nan", "inf", "no-company", "no-period"])
async def test_a_total_never_takes_what_is_no_amount(wrong, field):
    store, loose = InMemoryUsageStore(), InMemoryUsageStore(unchecked=True)
    good = dict(scope="bakery-one", period=MONTH, billable_tokens=1, provider_cost_usd=0.1)
    assert (await refused(store.add(**{**good, **wrong})))[1] == field
    assert await store.total("bakery-one", MONTH) == 0
    if field in ("scope", "period") or wrong.get("billable_tokens") == 2 ** 53 + 1:
        await loose.add(**{**good, **wrong})                               # as given: it goes in
    else:                                                                  # what is no amount does not
        assert (await refused(loose.add(**{**good, **wrong})))[1] == field
        assert await loose.provider_cost_brl("bakery-one", MONTH) == 0


def entry(usage_id="u1", tokens=10, usd=1.0, brl=5.0) -> UsageEntry:
    return UsageEntry(usage_id, tokens, usd, brl)


async def test_a_total_counts_an_id_once_in_any_period():
    store = InMemoryUsageStore()
    await store.add_once("bakery-one", MONTH, [entry("u1"), entry("u2", 5), entry("u1")])
    for period in (MONTH, "2031-06"):                      # repeated, and repeated after midnight
        await store.add_once("bakery-one", period, [entry("u1", brl=9.0), entry("u2", 5)])
    assert (await store.total("bakery-one", MONTH), await store.total("bakery-one", "2031-06")) == (15, 0)
    assert (await store.provider_cost_usd("bakery-one", MONTH),
            await store.provider_cost_brl("bakery-one", MONTH)) == (2.0, 10.0)
    await store.add_once("florist-two", MONTH, [entry("u1", 7)])               # another company's u1
    assert await store.total("florist-two", MONTH) == 7


@pytest.mark.parametrize("unchecked", [False, True])
@pytest.mark.parametrize("bad, code", [
    (entry("u1", 11), "usage_id_reused"), (entry("u1", 10, 1.5), "usage_id_reused"),
    (entry(""), "usage_id_missing"), (entry(" "), "usage_id_missing"), (entry(None), "usage_id_missing"),
    (entry("u9", -1), "negative"), (entry("u9", 1, math.nan), "not_finite")],
    ids=["tokens", "cost", "empty", "blank", "none", "negative", "nan"])
async def test_a_total_takes_all_the_entries_or_none(bad, code, unchecked):
    store = InMemoryUsageStore(unchecked=unchecked)
    await store.add_once("bakery-one", MONTH, [entry("u1")])
    assert (await refused(store.add_once("bakery-one", MONTH, [entry("u2"), bad])))[0] == code
    assert await store.total("bakery-one", MONTH) == 10
    await store.add_once("bakery-one", MONTH, [entry("u2")])                   # and u2 is not lost
    assert await store.total("bakery-one", MONTH) == 20


@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "unchecked"])
async def test_the_fine_ledger_holds_an_id_once(rules):
    store = await ledger(row(usage_id="u1"), row(usage_id="u1"), rules=rules)
    await store.record_many([row(usage_id="u1", created_at=0.0), row(usage_id="u2")])
    await store.record_many([row(usage_id="u1", tenant_id="florist-two", total_tokens=4)])
    assert (await store.by_stage("bakery-one"))[0].count == 2
    for other in (row(usage_id="u1", total_tokens=11), row(usage_id="u1", provider_cost_usd=2.0)):
        assert await refused(store.record_many([row(usage_id="u3"), other])) == (
            "usage_id_reused", "usage_id")
    await store.record_many([row(), row()])                                    # no id: written each time
    assert (await store.by_stage("bakery-one"))[0].count == 4


async def test_totals_of_nobody_are_not_zero_they_are_refused():
    store = InMemoryUsageStore()
    for ask in (store.total, store.provider_cost_usd, store.provider_cost_brl,
                store.claim_overage_billing, store.release_overage_billing):
        assert await refused(ask("", MONTH)) == ("company_missing", "scope")
        assert await refused(ask("bakery-one", "")) == ("period_missing", "period")


@pytest.mark.parametrize("almost", ["false", 0, None])
def test_the_switch_that_takes_anything_is_a_literal(almost):
    with pytest.raises(LedgerRefused):
        InMemoryUsageStore(unchecked=almost)


# ── writing rows ──────────────────────────────────────────────────────────────────────────
async def test_one_bad_row_writes_none_of_them():
    store = InMemoryUsageEventStore(RULES, clock=lambda: NOW)
    good, bad = row(), row(total_tokens=math.nan)
    assert await refused(store.record_many([good, bad])) == ("not_finite", "total_tokens")
    assert await store.by_stage("bakery-one") == []
    loose = await ledger(rules=AS_GIVEN)
    for spoiled in (row(total_tokens=-7), row(provider_cost_usd=math.nan), row(fx_usd_brl=-1.0)):
        assert (await refused(loose.record_many([row(), spoiled])))[0] in ("negative", "not_finite")
    assert await loose.by_stage("bakery-one") == []


async def test_taken_as_given_an_event_changed_after_it_was_written_spoils_no_sum():
    held = row()
    store = await ledger(row(), held, rules=AS_GIVEN)
    held.provider_cost_usd = math.nan                  # the ledger holds the event itself
    for ask in (store.tenant_spend("bakery-one"), store.by_stage("bakery-one"),
                store.daily_spend_brl(tenant_id="bakery-one")):
        assert await refused(ask) == ("not_finite", "provider_cost_usd")


async def test_a_row_with_no_instant_takes_the_clock():
    unstamped, stamped = row(created_at=0.0, session_id="s0"), row()
    store = await ledger(unstamped, stamped)
    assert (unstamped.created_at, stamped.created_at) == (NOW, NOW - 60)
    got = await store.spend_breakdown("bakery-one", granularity="session", since=NOW,
                                      until=NOW + 1, limit=5)
    assert [g.key for g in got.groups] == ["s0"]


async def test_what_was_recorded_does_not_change_with_the_event():
    event = row()
    store = await ledger(event)
    event.tenant_id, event.provider_cost_usd = "florist-two", 99.0
    assert await store.tenant_spend("bakery-one") == 1.0
    assert await store.tenant_spend("florist-two") == 0


# ── the same rows, for every report ───────────────────────────────────────────────────────
async def filled() -> InMemoryUsageEventStore:
    return await ledger(
        row(tokens_in=80, tokens_out=20, total_tokens=100, key_origin="tenant"),
        row(model="m2", total_tokens=7, provider_cost_usd=0.5, fx_usd_brl=0.0,
            key_origin="platform", identity_id="ivo"),
        row(is_lean=True, total_tokens=3, provider_cost_usd=0.25, key_origin="somebody"),
        row(total_tokens=200, provider_cost_usd=2.0, fx_usd_brl=6.0, created_at=NOW - 90_000),
        row(period="2031-04", total_tokens=1000, provider_cost_usd=10.0, created_at=NOW - 3e6),
        row(stage="night_sweep", total_tokens=50, provider_cost_usd=4.0, identity_id=""),
        row(tenant_id="florist-two", total_tokens=9999, provider_cost_usd=77.0))


async def test_by_stage_groups_by_stage_model_and_handover():
    store = await filled()
    assert isinstance(store, UsageEventStore)
    got = await store.by_stage("bakery-one", period=MONTH)
    assert [(u.stage, u.model, u.is_lean, u.count, u.total_tokens) for u in got] == [
        ("answer", "m1", False, 2, 300), ("night_sweep", "m1", False, 1, 50),
        ("answer", "m2", False, 1, 7), ("answer", "m1", True, 1, 3)]
    top = got[0]
    assert (top.tokens_in, top.tokens_out) == (88, 22)
    # Each row at its own rate: 1.0×5 + 2.0×6, and never (1.0+2.0) at one of the two.
    assert (top.provider_cost_usd, top.provider_cost_brl) == (3.0, 17.0)
    assert got[2].provider_cost_brl == 0.5 * 4.0                            # the named rate
    assert sum(u.total_tokens for u in await store.by_stage("bakery-one")) == 1360


async def test_since_is_inclusive():
    store = await filled()
    at = await store.by_stage("bakery-one", since=NOW - 60)
    assert sum(u.count for u in at) == 4
    assert await store.by_stage("bakery-one", since=NOW - 59.5) == []


async def test_cost_and_tokens_by_whose_key_it_was():
    store = await filled()
    split = await store.cost_brl_by_key_origin("bakery-one", period=MONTH)
    assert split == {"tenant": 5.0, "platform": 2.0, "unknown": 0.25 * 5 + 12.0 + 20.0}
    assert await store.origin_tokens("bakery-one", period=MONTH) == {
        "tenant": 100, "platform": 7, "somebody": 3, None: 250}
    assert await store.origin_tokens("bakery-one", since=NOW) == {}


async def test_spend_and_the_largest_spenders():
    store = await filled()
    assert await store.tenant_spend("bakery-one", period=MONTH) == 7.75
    assert await store.tenant_spend("bakery-one") == 17.75
    top = await store.top_identities("bakery-one", period=MONTH, limit=2)
    assert top == [
        {"identity_id": "", "spend": 4.0, "spend_brl": 20.0, "total_tokens": 50},
        {"identity_id": "rosa", "spend": 3.25, "spend_brl": 18.25, "total_tokens": 303}]
    assert await store.top_identities("bakery-one", limit=0) == []
    assert len(await store.top_identities("bakery-one", since=NOW - 60, limit=9)) == 3


async def test_by_skill_adds_up_to_the_same_total():
    store = await filled()
    by_skill = await store.skill_cost("bakery-one", period=MONTH)
    by_stage = await store.by_stage("bakery-one", period=MONTH)
    assert by_skill.total_tokens == sum(u.total_tokens for u in by_stage) == 360
    assert by_skill.total_cost_brl == pytest.approx(sum(u.provider_cost_brl for u in by_stage))
    assert by_skill.memory.tokens == 50


# ── the daily ceiling ─────────────────────────────────────────────────────────────────────
async def test_the_ceiling_counts_the_window_without_the_upkeep():
    store = await filled()
    assert await store.daily_spend_brl(tenant_id="bakery-one") == 5.0 + 2.0 + 1.25
    assert await store.daily_tokens(tenant_id="bakery-one") == 110
    assert await store.daily_spend_brl(tenant_id="bakery-one", identity_id="ivo") == 2.0
    assert await store.daily_tokens(tenant_id="bakery-one", identity_id="ivo") == 7
    assert await store.daily_tokens(tenant_id="bakery-one", window_s=90_000) == 310
    assert await store.daily_tokens(tenant_id="bakery-one", window_s=59) == 0


async def test_a_ceiling_with_no_company_is_refused_or_asked_for_by_name():
    store = await filled()
    for read, everybody in ((store.daily_spend_brl, 8.25 + 385.0), (store.daily_tokens, 10_109)):
        for nobody in (None, "", " "):
            assert await refused(read(tenant_id=nobody)) == ("company_missing", "tenant_id")
        assert await read(tenant_id=None, across_companies=True) == everybody
        assert await refused(read(tenant_id="", across_companies=True)) == (
            "company_missing", "tenant_id")
        assert await refused(read(tenant_id=None, across_companies="yes")) == (
            "not_a_switch", "across_companies")
        # Naming one is naming one, whatever the switch says.
        assert await read(tenant_id="florist-two", across_companies=True) == await read(
            tenant_id="florist-two")


@pytest.mark.parametrize("nobody", [None, "", " "])
async def test_a_slice_of_the_ceiling_has_no_company_free_form(nobody):
    store = await filled()
    for ask in (store.session_spend_brl(tenant_id=nobody, session_prefix="s"),
                store.synthetic_spend_brl(tenant_id=nobody, prefix="r")):
        assert await refused(ask) == ("company_missing", "tenant_id")


@pytest.mark.parametrize("window", [math.nan, math.inf, -1.0, 0, True, 3_155_760_001])
async def test_a_window_that_selects_nothing_would_read_as_no_spend(window):
    store = await filled()
    for ask in (store.daily_spend_brl(tenant_id="bakery-one", window_s=window),
                store.daily_tokens(tenant_id="bakery-one", window_s=window),
                store.session_spend_brl(tenant_id="bakery-one", session_prefix="s",
                                        window_s=window),
                store.synthetic_spend_brl(tenant_id="bakery-one", prefix="r", window_s=window)):
        assert (await refused(ask))[1] == "window_s"


async def test_a_slice_of_the_ceiling_is_the_same_sum_narrowed():
    store = await filled()
    assert await store.synthetic_spend_brl(tenant_id="bakery-one", prefix="ro") == 6.25
    assert await store.synthetic_spend_brl(tenant_id="bakery-one", prefix="") == 0
    assert await store.session_spend_brl(tenant_id="bakery-one", session_prefix="s1") == 8.25
    assert await store.session_spend_brl(tenant_id="bakery-one", session_prefix="") == 0
    assert await store.session_spend_brl(tenant_id="bakery-one", session_prefix="1") == 0


# ── a blank name reads nobody's rows ──────────────────────────────────────────────────────
async def test_every_read_names_a_company():
    store = await filled()
    for ask in (store.by_stage(""), store.cost_brl_by_key_origin(""), store.origin_tokens(""),
                store.skill_cost(""), store.tenant_spend(""), store.top_identities("", limit=3),
                store.conversation_spend_brl(tenant_id="", identity_ids=[], room_prefixes=[]),
                store.identity_spend_summary("", "rosa", onboarded_at=None),
                store.spend_breakdown("", granularity="day", since=0, until=NOW, limit=3)):
        assert await refused(ask) == ("company_missing", "tenant_id")


async def test_a_blank_person_or_room_is_not_everybody():
    store = await filled()
    window = dict(granularity="model", since=0, until=NOW, limit=3)
    for ask in (store.daily_spend_brl(tenant_id="bakery-one", identity_id=""),
                store.daily_tokens(tenant_id="bakery-one", identity_id=" "),
                store.identity_spend_summary("bakery-one", "", onboarded_at=None),
                store.identity_spend_summary("bakery-one", None, onboarded_at=None),
                store.spend_breakdown("bakery-one", identity_id="", **window)):
        assert await refused(ask) == ("identity_missing", "identity_id")
    assert await refused(store.conversation_spend_brl(
        tenant_id="bakery-one", identity_ids=["rosa", ""], room_prefixes=[])) == (
            "identity_missing", "identity_ids")
    assert await refused(store.spend_breakdown("bakery-one", room_prefix="", **window)) == (
        "prefix_missing", "room_prefix")


@pytest.mark.parametrize("wrong, field", [
    ({"since": math.nan}, "since"), ({"until": math.nan}, "until"), ({"until": None}, "until"),
    ({"since": "0"}, "since"), ({"limit": True}, "limit"), ({"limit": 2.5}, "limit"),
    ({"granularity": "hour"}, "granularity"), ({"granularity": None}, "granularity"),
    ({"tz_name": "Mars/Base"}, "tz_name")], ids=lambda v: v if isinstance(v, str) else "-".join(v))
async def test_a_window_that_cannot_be_cut_is_refused(wrong, field):
    store = await filled()
    asked = dict(granularity="day", since=0, until=NOW, limit=3)
    assert (await refused(store.spend_breakdown("bakery-one", **{**asked, **wrong})))[1] == field


async def test_reads_check_the_filter_they_were_given():
    store = await filled()
    assert await refused(store.by_stage("bakery-one", since=math.nan)) == ("not_finite", "since")
    assert await refused(store.by_stage("bakery-one", period="")) == ("period_missing", "period")
    assert (await refused(store.top_identities("bakery-one", limit=-1)))[1] == "limit"


async def test_taken_as_given_the_ledger_holds_the_event_itself():
    event = row()
    store = await ledger(event, rules=AS_GIVEN)
    event.provider_cost_usd = 9.0
    assert await store.tenant_spend("bakery-one") == 9.0


@pytest.mark.parametrize("nobody", [None, "", "  "], ids=["none", "empty", "blank"])
@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "unchecked"])
async def test_a_company_that_came_out_empty_is_not_every_company(rules, nobody):
    """Two companies, 605.00 between them, and a window asked for with no company at all."""
    store = await ledger(row(provider_cost_usd=1.0, fx_usd_brl=5.0),
                         row(tenant_id="florist-two", provider_cost_usd=100.0, fx_usd_brl=6.0),
                         rules=rules)
    everybody = dict(tenant_id=None, across_companies=True)
    assert await store.daily_spend_brl(**everybody) == 605.0
    for ask in (store.daily_spend_brl(tenant_id=nobody), store.daily_tokens(tenant_id=nobody),
                store.session_spend_brl(tenant_id=nobody, session_prefix="s"),
                store.session_spend_brl(tenant_id=nobody, session_prefix=""),
                store.synthetic_spend_brl(tenant_id=nobody, prefix="test-")):
        assert await refused(ask) == ("company_missing", "tenant_id")
    for almost in (1, "yes"):
        assert (await refused(store.daily_spend_brl(tenant_id=nobody, across_companies=almost)))[0] in (
            "company_missing", "not_a_switch")


async def test_taken_as_given_a_read_checks_nothing():
    store = await ledger(row(identity_id=None), rules=AS_GIVEN)
    assert await store.top_identities("bakery-one", limit=-1) == []
    assert await store.conversation_spend_brl(
        tenant_id="bakery-one", identity_ids=[""], room_prefixes=[]) == ({"": 5.0}, {})
    assert await store.by_stage("") == []
    assert await store.daily_spend_brl(tenant_id=None, across_companies=True) == 5.0
    assert await store.daily_tokens(tenant_id="bakery-one", window_s=math.nan) == 0
    assert (await store.identity_spend_summary("", "", onboarded_at=None)).has_rows is False
    assert (await store.spend_breakdown("bakery-one", granularity="model", since=0, until=NOW,
                                        limit=3, room_prefix="", identity_id=None)).calls == 1


# ── rooms and one-to-one conversations ────────────────────────────────────────────────────
async def talk() -> InMemoryUsageEventStore:
    return await ledger(
        row(provider_cost_usd=1.0), row(provider_cost_usd=0.5),
        row(provider_cost_usd=2.0, session_id="bakery-one/room/oven/rosa"),
        row(provider_cost_usd=3.0, session_id="bakery-one/room/oven/ivo", identity_id="ivo"),
        row(provider_cost_usd=4.0, session_id="bakery-one/room/yard/ivo", identity_id="ivo",
            period="2031-04"),
        row(stage="night_sweep", provider_cost_usd=50.0),
        row(tenant_id="florist-two", provider_cost_usd=60.0))


async def test_what_was_said_in_a_room_is_the_rooms():
    store = await talk()
    ask = dict(tenant_id="bakery-one", identity_ids=["rosa", "ivo", "new"],
               room_prefixes=["bakery-one/room/oven/", "bakery-one/room/yard/", ""])
    people, rooms = await store.conversation_spend_brl(**ask, period=MONTH)
    assert people == {"rosa": 7.5, "ivo": 0.0, "new": 0.0}
    assert rooms == {"bakery-one/room/oven/": 25.0, "bakery-one/room/yard/": 0.0, "": 0.0}
    assert (await store.conversation_spend_brl(**ask))[1]["bakery-one/room/yard/"] == 20.0
    # A row joins ONE room, the first prefix that fits.
    first = await store.conversation_spend_brl(
        tenant_id="bakery-one", identity_ids=[],
        room_prefixes=["bakery-one/room/", "bakery-one/room/oven/"])
    assert first == ({}, {"bakery-one/room/": 45.0, "bakery-one/room/oven/": 0.0})


async def test_a_ledger_that_was_not_told_what_a_room_is_does_not_guess():
    store = await ledger(row(), rules=LedgerRules(unstamped_rate=4.0))
    assert await refused(store.conversation_spend_brl(
        tenant_id="bakery-one", identity_ids=["rosa"], room_prefixes=[])) == (
            "rooms_unknown", "rules.rooms")
    for cut in ("group", "group_member"):
        assert await refused(store.spend_breakdown(
            "bakery-one", granularity=cut, since=0, until=NOW, limit=3)) == (
                "rooms_unknown", "rules.rooms")


async def test_a_window_is_cut_after_it_is_narrowed():
    store = await talk()

    async def cut(granularity, **narrow):
        got = await store.spend_breakdown("bakery-one", granularity=granularity, since=0,
                                          until=NOW, limit=9, **narrow)
        return {g.key: g.cost_brl for g in got.groups}

    assert await cut("group") == {"oven": 25.0, "yard": 20.0}
    assert await cut("group_member") == {"ivo": 35.0, "rosa": 10.0}
    assert await cut("group_member", room_prefix="bakery-one/room/oven/") == {
        "ivo": 15.0, "rosa": 10.0}
    assert await cut("user", identity_id="ivo") == {"ivo": 35.0}
    assert await cut("user") == {"rosa": 7.5 + 10.0 + 250.0, "ivo": 35.0}
    got = await store.spend_breakdown("bakery-one", granularity="user", since=0, until=NOW, limit=1)
    assert (len(got.groups), got.group_count, got.groups[0].by_model) == (1, 2, ())


async def test_a_row_with_no_session_and_nobody_matches_no_name():
    """A column nobody filled is not the word "None"."""
    seen = []
    rules = LedgerRules(unstamped_rate=4.0, rooms=RoomRules(
        is_room_line=lambda sid, _company: bool(seen.append(sid)), room_of=str))
    store = await ledger(row(session_id=None, identity_id=None), rules=rules)
    assert await store.session_spend_brl(tenant_id="bakery-one", session_prefix="None") == 0
    assert await store.synthetic_spend_brl(tenant_id="bakery-one", prefix="None") == 0
    assert await store.conversation_spend_brl(tenant_id="bakery-one", identity_ids=["None"],
                                              room_prefixes=["None"]) == ({"None": 0.0},
                                                                          {"None": 0.0})
    window = dict(since=0, until=NOW, limit=3)
    named = await store.spend_breakdown("bakery-one", granularity="model", room_prefix="None",
                                        **window)
    assert named.calls == 0
    await store.spend_breakdown("bakery-one", granularity="group", **window)
    assert seen == [""]


async def test_the_end_of_a_window_is_outside_it():
    store = await ledger(row(created_at=NOW - 10), row(created_at=NOW))
    got = await store.spend_breakdown("bakery-one", granularity="model", since=NOW - 10, until=NOW,
                                      limit=3)
    assert got.calls == 1


# ── one person ────────────────────────────────────────────────────────────────────────────
async def test_a_persons_spend_is_split_at_the_instant():
    at = datetime(2031, 5, 10, 12, tzinfo=timezone.utc)
    store = await ledger(
        row(created_at=at.timestamp() - 200_000, provider_cost_usd=1.0, total_tokens=11),
        row(created_at=at.timestamp() - 1, provider_cost_usd=2.0, session_id="", stage="speech"),
        row(created_at=at.timestamp(), provider_cost_usd=4.0, session_id="s2"),
        row(created_at=at.timestamp() + 9, provider_cost_usd=8.0, session_id="s2"),
        row(identity_id="ivo", provider_cost_usd=100.0),
        row(tenant_id="florist-two", provider_cost_usd=100.0))
    got = await store.identity_spend_summary("bakery-one", "rosa", onboarded_at=at)
    assert (got.acquisition_cost_brl, got.maintenance_cost_brl, got.cost_brl) == (15.0, 60.0, 75.0)
    assert (got.acquisition_tokens, got.tokens, got.tokens_in, got.tokens_out) == (21, 41, 32, 8)
    assert (got.sessions, got.acquisition_complete, got.has_rows) == (2, True, True)
    assert got.by_stage == (StageSpend("answer", 31, 65.0), StageSpend("speech", 10, 10.0))
    assert (got.first_at, got.last_at) == (datetime.fromtimestamp(at.timestamp() - 200_000,
                                                                  timezone.utc),
                                           datetime.fromtimestamp(at.timestamp() + 9,
                                                                  timezone.utc))
    assert got.active_days == (date(2031, 5, 8), date(2031, 5, 10))


async def test_with_no_instant_everything_so_far_is_acquisition():
    store = await ledger(row(), row())
    got = await store.identity_spend_summary("bakery-one", "rosa", onboarded_at=None)
    assert (got.acquisition_cost_brl, got.maintenance_cost_brl) == (10.0, 0.0)
    assert got.acquisition_complete is False
    nobody = await store.identity_spend_summary("bakery-one", "new", onboarded_at=None)
    assert not nobody.has_rows and nobody.active_days == () and nobody.cost_brl == 0


async def test_an_instant_with_no_zone_splits_nothing():
    store = await ledger(row())
    assert await refused(store.identity_spend_summary(
        "bakery-one", "rosa", onboarded_at=datetime(2031, 5, 1))) == ("naive_time", "onboarded_at")
    assert aware(None) is None


# ── the pieces a store in SQL shares ──────────────────────────────────────────────────────
def test_the_filter_that_leaves_upkeep_out():
    assert maintenance_exclusion_sql({"b", "a"}) == (
        " AND COALESCE(stage, '') <> ALL(%s)", [["a", "b"]])
    assert maintenance_exclusion_sql(frozenset())[1] == [[]]
    with pytest.raises(LedgerRefused):
        maintenance_exclusion_sql("night_sweep")


def test_a_prefix_matches_itself_and_nothing_else():
    assert like_prefix_pattern("a_b%c\\d") == "a\\_b\\%c\\\\d%"
    for blank in ("", None):
        with pytest.raises(LedgerRefused) as caught:
            like_prefix_pattern(blank)
        assert (caught.value.code, caught.value.field) == ("prefix_missing", "prefix")
    assert like_prefix_pattern("", blank_matches_everything=True) == "%"
    with pytest.raises(LedgerRefused):
        like_prefix_pattern("", blank_matches_everything=1)
