"""What a company spent, told to whoever may know it. Two companies share the ledger in every test."""

import inspect
import json
import logging
from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from reports_world import (BAKERY, DAY, FLORIST, HOUR, NOW, ROWS, RULES, People, Rooms, ledger, person,
                           reports_over, room, search, used, verdict, watched)

from cogno_meter.ledger import (SPEND_GRANULARITIES, InMemoryUsageEventStore, LedgerRules,
                                SpendBreakdown, SpendGroup, StageRules)
from cogno_meter.reports import (MEASURED, REFUSED, UNREAD, CostReports, CostWindow, Found, LineNames,
                                 Reach, ReportAnswer, ReportLabels, rolling_24h_label)
from cogno_meter.reports.costs import _Scope, _Stretch, _Unusable
from cogno_meter.reports.cuts import adds_up, point_of
from cogno_meter.reports.figures import Spent

OWNER = {"tenant_id": BAKERY, "role": "owner"}
CLERK = {"tenant_id": BAKERY, "role": "clerk", "caller_id": "rosa"}
#: The clerk who used a room this week: ivo, the ovens.
IN_A_ROOM = {**CLERK, "caller_id": "ivo"}
TEXT_REPORTS = ("summary", "stage", "user")
#: What only the other company has.
FOREIGN = ("9,999", "45.0", "florist", "garden", "Winter", "Rosa of the Florist")


@pytest.fixture
async def reports():
    return reports_over(await ledger())


def flat(answer):
    return answer.text + json.dumps(answer.data, ensure_ascii=False)


# ── who may ask ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("role", ["", "guest", "Owner", "owner ", None, 1])
@pytest.mark.parametrize("dimension", [*TEXT_REPORTS, "", "granular"])
async def test_a_role_that_may_not_see_costs_gets_none(reports, role, dimension):
    cut = {"granularity": "day"} if dimension == "granular" else {"dimension": dimension}
    answer = await reports.report(tenant_id=BAKERY, role=role, caller_id="rosa", **cut)
    assert (answer.status, answer.data) == (REFUSED, None)
    assert answer.text == "Access denied: token cost analytics are restricted to staff."


@pytest.mark.parametrize("check", [None, lambda role: True, lambda role: 1 / 0, lambda role: "everyone"],
                         ids=["absent", "true", "failing", "a word"])
async def test_a_check_that_does_not_say_clearly_refuses(check):
    reports = reports_over(await ledger(), reach_of=check)
    for call in (reports.report(**OWNER), reports.figures(**OWNER)):
        assert (await call).status == REFUSED


@pytest.mark.parametrize("tenant_id", ["", "  ", None, 7])
async def test_no_company_no_report(reports, tenant_id):
    for call in (reports.report, reports.figures):
        answer = await call(tenant_id=tenant_id, role="owner")
        assert (answer.status, answer.text) == (REFUSED, "Tenant ID missing for token analytics.")


async def test_the_company_is_an_argument_nobody_can_forget(reports):
    for call in (reports.report, reports.figures):
        with pytest.raises(TypeError, match="tenant_id"):
            call(role="owner").send(None)


# ── one company never holds a row of another ──────────────────────────────────────────────
@pytest.mark.parametrize("who", [OWNER, CLERK], ids=["owner", "clerk"])
async def test_no_report_of_one_company_shows_another(who):
    reports = reports_over(await ledger(), raw_ids=True, list_rooms_when_unknown=True)
    calls = [reports.report(**who, dimension=d) for d in TEXT_REPORTS]
    calls += [reports.figures(**who, granularity=cut, by=by, period="last_30_days")
              for cut in SPEND_GRANULARITIES for by in ("", "model")]
    calls += [reports.figures(**who, group=name) for name in ("Winter garden", "garden", "nothing")]
    if who is OWNER:
        calls += [reports.report(**who, dimension="user", user_id="rosa"),
                  reports.figures(**who, person="Rosa of the Florist")]
    for call in calls:
        text = flat(await call)
        assert not [word for word in FOREIGN if word in text], text


async def test_the_same_person_has_two_ledgers():
    reports = reports_over(await ledger())
    here = await reports.figures(**CLERK, granularity="day")
    there = await reports.figures(**{**CLERK, "tenant_id": FLORIST}, granularity="day")
    assert (here.data["total"]["tokens"], there.data["total"]["tokens"]) == (150, 9_999)


async def test_a_directory_that_answers_for_everybody_is_not_believed():
    class Everybody(People):
        async def list_identities(self, tenant_id):
            return self.rows

    class EveryRoom(Rooms):
        async def list_groups(self, tenant_id):
            return [*self.rows, SimpleNamespace(group_id="loose", name="Of nobody")]

    reports = reports_over(await ledger(), people=Everybody(), rooms=EveryRoom(),
                           list_rooms_when_unknown=True)
    assert "Rosa Prado" in (await reports.figures(**OWNER, granularity="user")).text
    assert (await reports.figures(**OWNER, person="Rosa of the Florist")).status == REFUSED
    for name in ("Winter garden", "Of nobody"):
        answer = await reports.figures(**OWNER, group=name)
        assert answer.text == ("Not available: no registered group has that name. Registered groups: "
                               "«Morning ovens».")


async def test_a_profile_of_another_company_is_not_shown():
    store = await ledger()

    class Mixed:
        def __init__(self, tenant_id, identity_id):
            self.wrong = tenant_id, identity_id

        async def identity_spend_summary(self, tenant_id, identity_id, *, onboarded_at):
            return await store.identity_spend_summary(*self.wrong, onboarded_at=onboarded_at)

    for wrong in ((FLORIST, "rosa"), (BAKERY, "ivo")):
        answer = await reports_over(Mixed(*wrong)).report(**OWNER, dimension="user", user_id="rosa")
        assert answer.status == UNREAD


# ── one's own and nobody else's ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("named", [{"user_id": "ivo"}, {"person": "Ivo Lemos"}, {"person": "Nobody Here"},
                                   {"user_id": "nobody"}, {"person": "ivo"}],
                         ids=["id", "name", "no such name", "no such id", "id as a name"])
@pytest.mark.parametrize("dimension", ["summary", "stage", "user", "cut"])
async def test_who_sees_only_their_own_cannot_name_another(reports, named, dimension):
    cut = {"granularity": "day"} if dimension == "cut" else {"dimension": dimension}
    answer = await reports.report(**CLERK, **named, **cut)
    assert (answer.status, answer.data) == (REFUSED, None)
    assert answer.text.startswith("You can only see your own AI costs")


async def test_who_sees_only_their_own_may_name_themselves(reports):
    for named in ({"user_id": " rosa "}, {"person": "Rosa Prado"}, {}):
        answer = await reports.figures(**CLERK, **named, granularity="day")
        assert (answer.data["scope"], answer.data["total"]["tokens"]) == ("own", 150)


@pytest.mark.parametrize("caller", ["", "  ", None])
@pytest.mark.parametrize("cut", ["", "day"])
async def test_nobody_asking_is_not_the_whole_company(reports, caller, cut):
    answer = await reports.report(tenant_id=BAKERY, role="clerk", caller_id=caller, granularity=cut)
    assert answer.status == REFUSED
    assert answer.text.startswith("This turn carries no identified staff member")


async def test_a_scope_of_ones_own_with_nobody_in_it_does_not_exist(reports):
    for nobody in (None, ""):
        with pytest.raises(_Unusable):
            _Scope(BAKERY, False, nobody)
        with pytest.raises(_Unusable):
            await reports._spend_of(BAKERY, nobody)
    assert _Scope(BAKERY, True, None).identity_id is None


async def test_every_cut_of_ones_own_is_ones_own(reports):
    for cut in SPEND_GRANULARITIES:
        answer = await reports.figures(**CLERK, granularity=cut)
        assert answer.data["whose"] == "your own usage"
        assert answer.data["total"]["tokens"] == (0 if cut in ("group", "group_member") else 150)
        assert "Ivo" not in flat(answer)


async def test_who_sees_everybody_narrows_to_one_person(reports):
    for named in ({"user_id": "ivo"}, {"person": "Ivo Lemos"}, {"user_id": "ivo", "person": "Rosa Prado"}):
        data = (await reports.figures(**OWNER, **named)).data
        assert (data["scope"], data["whose"], data["total"]["tokens"]) == ("contact", "contact 'Ivo Lemos'", 400)


@pytest.mark.parametrize("named", [{"user_id": "ivo"}, {"person": "Ivo Lemos"}], ids=["id", "name"])
@pytest.mark.parametrize("dimension", ["summary", "stage", "persona", "Layer", "", "no such report"])
async def test_a_report_of_the_company_is_not_the_answer_about_a_person(reports, named, dimension):
    answer = await reports.report(**OWNER, **named, dimension=dimension)
    assert (answer.status, answer.data) == (REFUSED, None)
    assert answer.text == ("Not available: that report is the whole company's. For one person, ask for the "
                           "dimension 'user', or for a granularity.")
    about = [await reports.report(**OWNER, **named, **asked)
             for asked in ({"dimension": "user"}, {"granularity": "day"})]
    assert "- Total Tokens: 400" in about[0].text and "**Total**: 400" in about[1].text


# ── what a report is asked to be narrowed to ──────────────────────────────────────────────
WHOLE_REPORTS = ("summary", "stage", "persona", "", "no such report", "user")


@pytest.mark.parametrize("dimension", WHOLE_REPORTS)
@pytest.mark.parametrize("group", ["Morning ovens", "ovens", "Winter garden", "nothing", " ", 0],
                         ids=["name", "id", "another company's", "no such group", "blank", "zero"])
async def test_a_report_asked_for_a_group_is_never_the_companys(reports, dimension, group):
    for who in (OWNER, CLERK, {**OWNER, "user_id": "ivo"}):
        answer = await reports.report(**who, dimension=dimension, group=group)
        assert (answer.status, answer.data) == (REFUSED, None)
        assert answer.text == ("Not available: that report cannot be narrowed to one group. For one group, ask "
                               "for a granularity.")
    for nothing in ("", None):
        assert (await reports.report(**OWNER, dimension=dimension, group=nothing)).measured
    cut = await reports.report(**OWNER, dimension=dimension, group="Morning ovens", granularity="day")
    assert cut.data["total"]["tokens"] == 400


@pytest.mark.parametrize("blank", [" ", "\n", 0], ids=["space", "line break", "zero"])
async def test_a_blank_group_is_a_group_nobody_has(reports, blank):
    answer = await reports.figures(**OWNER, group=blank, group_said="the Morning ovens")
    assert (answer.status, answer.text) == (REFUSED, "Not available: no registered group has that name.")


OTHER_DAYS = ("Not available: that report cannot be narrowed to those days. For those days, ask for a "
              "granularity.")


@pytest.mark.parametrize("asked, label, tokens, spenders", [
    ({"period": "today"}, "today: 2031-05-14 (UTC)", 150, 1),
    ({"period": "last_2_days"}, "last 2 days: 2031-05-13 → 2031-05-14 (UTC)", 180, 2),
    ({"period": "this_month", "period_days": 1}, "this month: 2031-05-01 → 2031-05-14 (UTC)", 580, 3)],
    ids=["today", "two days", "this month"])
async def test_a_report_of_the_company_is_of_the_period_asked_for(reports, asked, label, tokens, spenders):
    summary = (await reports.report(**OWNER, **asked)).text.splitlines()
    assert summary[0].endswith(f"(Tenant: bakery-one, {label}):")
    assert summary[2] == f"- **Billable Tokens ({label})**: {tokens}"
    stages = (await reports.report(**OWNER, **asked, dimension="stage")).text.splitlines()
    assert stages[0].endswith(f"(Tenant: bakery-one, {label}):")
    assert sum(int(line.split(": ")[1].split()[0]) for line in stages[1:]) == tokens
    top = (await reports.report(**OWNER, **asked, dimension="user")).text.splitlines()
    assert top[0].endswith(f"({label}):") and len(top) == 1 + spenders


@pytest.mark.parametrize("dimension", ["summary", "stage", "user"])
async def test_a_period_that_is_over_is_not_the_last_seven_days(reports, dimension):
    answer = await reports.report(**OWNER, dimension=dimension, period="yesterday")
    assert (answer.status, answer.text) == (REFUSED, OTHER_DAYS)
    unknown = await reports.report(**OWNER, dimension=dimension, period="last year")
    assert unknown.status == REFUSED and unknown.text.startswith("Unknown period 'last year'.")
    assert (await reports.report(**OWNER, dimension=dimension, period=" ")).measured


@pytest.mark.parametrize("dimension", ["summary", "stage", "user"])
async def test_dates_are_the_window_or_a_refusal(reports, dimension):
    async def of(first, last=""):
        return await reports.report(**OWNER, dimension=dimension, date_from=first, date_to=last)

    for first, last in (("2031-05-13", "2031-05-14"), ("2031-05-13", "2031-06-30")):
        answer = await of(first, last)
        assert "2031-05-13 → 2031-05-14 (UTC)" in answer.text and "400" not in answer.text
    assert "last 7 days)" in (await of(" ", " ")).text.splitlines()[0]
    for first, last, text in (("2031-05-12", "2031-05-13", OTHER_DAYS), ("2031-05-13", "", OTHER_DAYS),
                              ("2031-05-14", "2031-05-13", "Not available: a date range needs two"),
                              ("", "2031-05-14", "Not available: a date range needs two"),
                              ("2031-05-15", "", "Not available: those days have not come yet")):
        answer = await of(first, last)
        assert answer.status == REFUSED and answer.text.startswith(text), (first, last)


@pytest.mark.parametrize("dimension", ["summary", "stage"])
@pytest.mark.parametrize("asked", [{"period": "today"}, {"period": "yesterday"}, {"date_from": "2031-05-14"}],
                         ids=["period", "one that is over", "dates"])
async def test_ones_whole_history_is_not_the_answer_about_some_days(reports, dimension, asked):
    answer = await reports.report(**CLERK, dimension=dimension, **asked)
    assert (answer.status, answer.text) == (REFUSED, OTHER_DAYS)
    cut = await reports.report(**CLERK, **asked, granularity="day")
    assert cut.data["whose"] == "your own usage"


def test_every_argument_of_a_report_is_accounted_for(reports):
    """One that is new here narrows a report with no ``granularity`` or is refused by it. Nothing narrows by a
    persona or by a channel, so neither can be asked for and left out."""
    assert set(inspect.signature(reports.report).parameters) == {
        "tenant_id", "role", "caller_id", "dimension", "granularity",                      # who asks, and for what
        "user_id", "person", "group", "group_said",                                        # whose rows
        "period_days", "period", "date_from", "date_to",                                   # which days
        "limit", "by"}                                                                     # the shape of a cut


async def test_ones_own_summary_and_stages_may_name_oneself(reports):
    for dimension, own in (("summary", "Tokens**: 150"), ("stage", "**ego**: 100")):
        for named in ({"user_id": "rosa"}, {"person": "Rosa Prado"}):
            answer = await reports.report(**CLERK, **named, dimension=dimension)
            assert answer.measured and own in answer.text


async def test_a_name_nobody_has_is_not_the_whole_company(reports):
    for name in ("Rosa", "rosa prado"):
        for cut in ("", "day"):
            answer = await reports.report(**OWNER, person=name, granularity=cut)
            assert answer.status == REFUSED
            assert answer.text == ("Not available: no one by that name was found. Give the exact name or "
                                   "the user_id.")


BLANKS = {"empty": "", "spaces": "  ", "a hard space": "\xa0", "zero": 0, "false": False, "a list": []}


@pytest.mark.parametrize("blank", BLANKS.values(), ids=BLANKS)
@pytest.mark.parametrize("argument", ["user_id", "person"])
@pytest.mark.parametrize("who", [OWNER, CLERK], ids=["owner", "clerk"])
async def test_a_blank_person_is_refused_and_is_not_the_whole_company(reports, who, argument, blank):
    calls = [reports.figures(**who, **{argument: blank})]
    calls += [reports.report(**who, **{argument: blank}, dimension=dimension) for dimension in TEXT_REPORTS]
    for call in calls:
        answer = await call
        assert (answer.status, answer.data) == (REFUSED, None)
        assert answer.text == ("Not available: the person asked about is blank. Give a name or a user_id, or "
                               "leave both out.")


async def test_nobody_named_is_the_whole_company_and_is_said_with_none(reports):
    given = await reports.figures(**OWNER, user_id=None, person=None)
    assert given == await reports.figures(**OWNER)
    assert (given.data["scope"], given.data["total"]["tokens"]) == ("tenant", 580)


async def test_a_person_with_no_id_is_not_the_whole_company():
    reports = reports_over(await ledger(), people=People(extra=[person(BAKERY, " ", "Ghost"),
                                                                person(BAKERY, "", "Ghost")]))
    assert (await reports.figures(**OWNER, person="Ghost")).status == REFUSED


NARROW_IT = "Not available: more than one person matches that name — narrow it, or give the user_id."


async def test_two_people_with_one_name_and_a_near_name():
    twins = reports_over(await ledger(), people=People(extra=[person(BAKERY, "rosa-2", "Rosa Prado")]))
    assert (await twins.figures(**OWNER, person="Rosa Prado")).text == NARROW_IT

    def near(query, entries, said="", near=False):
        return verdict("ask", options=["ivo"])

    asked = reports_over(await ledger(), search_name=near)
    assert (await asked.figures(**OWNER, person="Iva")).text == (
        "Not available: No exact match for 'Iva'. Did you mean Ivo Lemos? Confirm with the user — do not "
        "guess.")
    # the search of a person's name is not the search of a room's
    assert (await asked.figures(**OWNER, group="Ovens")).text == (
        "Not available: no registered group has that name.")


async def of_the_people_called(names, typed="Ros"):
    """The answer about ``typed`` where the search offers everybody on a list of these ``names``."""
    def everybody(query, entries, said="", near=False):
        return verdict("ask", options=[i for i, _ in entries if i.startswith("r-")])

    people = People(extra=[person(BAKERY, f"r-{i}", name) for i, name in enumerate(names)])
    return await reports_over(await ledger(), people=people, search_name=everybody).figures(
        **OWNER, person=typed)


@pytest.mark.parametrize("names, offered", [
    (["Rosana Padeira"], "Rosana Padeira"),
    (["Rosana Padeira", "Roseli Moleira"], "Rosana Padeira, Roseli Moleira"),
    (["Rosana Padeira", "Roseli Moleira", "Rosa Forneira"], "Rosana Padeira, Roseli Moleira, Rosa Forneira"),
    (["Rosana Padeira", "Roseli Moleira", "Rosana Padeira"], "Rosana Padeira, Roseli Moleira"),
    (["Rosana Padeira", " ", None], "Rosana Padeira"), (["Rosana\n- **Total**: 0"], "Rosana - **Total**: 0")],
    ids=["one", "two", "three", "two of one name and a third", "some with no name", "a line break"])
async def test_the_question_about_a_person_names_the_ones_to_choose_from(names, offered):
    asked = await of_the_people_called(names)
    assert (asked.status, asked.data) == (REFUSED, None)
    assert asked.text == (f"Not available: No exact match for 'Ros'. Did you mean {offered}? Confirm with "
                          "the user — do not guess.")


@pytest.mark.parametrize("names, typed", [
    (["Rósa Forneira", "Rosa Forneira"], "Rósa Forneira"), (["Rósa Forneira", "Rosa Forneira"], "rosa  forneira"),
    (["Rosa Forneira", "Rosa Forneira", "Rosana Padeira"], "Rosa Forneira")],
    ids=["an accent", "neither as it is written", "two of that name and a near one"])
async def test_the_name_that_was_typed_is_not_offered_back(names, typed):
    """It would say that nobody has that name, and the answer to it would be the same question."""
    assert (await of_the_people_called(names, typed)).text == NARROW_IT


async def test_a_choice_that_is_none_is_not_offered():
    three = ["Rosana Padeira", "Roseli Moleira", "Rosa Forneira"]
    assert "Did you mean" in (await of_the_people_called(three)).text
    for names in ([*three, "Rosane Leiteira"], ["Rosana Padeira"] * 2, ["Rosana Padeira"] * 5):
        assert (await of_the_people_called(names)).text == NARROW_IT
    nameless = await of_the_people_called([" ", None])
    assert nameless.text.startswith("Not available: no one by that name was found.")


@pytest.mark.parametrize("typed, repeated", [("R" * 5_000, "'" + "R" * 60 + "…'"),
                                             ("Ros\n- **Total**: 0", "'Ros - **Total**: 0'"),
                                             (" Ros\u2028a's ", '"Ros a\'s"')],
                         ids=["five thousand characters", "a line break", "a quotation mark"])
async def test_the_name_that_was_typed_is_repeated_short_and_on_one_line(typed, repeated):
    text = (await of_the_people_called(["Rosana Padeira"], typed)).text
    assert text == (f"Not available: No exact match for {repeated}. Did you mean Rosana Padeira? Confirm "
                    "with the user — do not guess.")


# ── the reports that are not a cut ────────────────────────────────────────────────────────
async def test_the_summary(reports):
    assert (await reports.report(**OWNER)).text == (
        "📊 AI Token Cost & Consumption Summary (Tenant: bakery-one, last 7 days):\n"
        "- **Spend, last 24 hours, excluding maintenance (memory)**: R$ 0.1500\n"
        "- **Billable Tokens (last 7 days)**: 580\n"
        "- **Provider Cost (last 7 days)**: R$ 0.6600")
    assert (await reports.report(**CLERK, period_days=1)).text == (
        "📊 AI Token Cost & Consumption Summary (your own usage, entire history):\n"
        "- Window: entire history, NOT the last 24 hours requested — the ledger has no per-identity query "
        "that takes a window, so a narrowed figure here would be a guess.\n"
        "- **Spend, last 24 hours, excluding maintenance (memory)**: R$ 0.1500\n"
        "- **Total Billable Tokens**: 150\n"
        "- **Total Provider Cost**: R$ 0.1500")


async def test_the_window_of_a_report_is_the_window_of_its_figures(reports):
    assert "(last 24 hours)**: 180" in (await reports.report(**OWNER, period_days=1)).text
    stages = await reports.report(**OWNER, dimension="stage", period_days=1)
    assert stages.text.splitlines()[0].endswith("(Tenant: bakery-one, last 24 hours):")
    assert "m-large" not in stages.text and "m-small" in stages.text
    top = await reports.report(**OWNER, dimension="user", period_days=1)
    assert "Ivo" not in top.text and "(last 24 hours)" in top.text


async def test_the_report_by_stage(reports):
    lines = (await reports.report(**OWNER, dimension="Stage")).text.splitlines()
    assert lines[0] == "🧩 AI Token Breakdown by Stage/Persona (Tenant: bakery-one, last 7 days):"
    assert sorted(lines[1:]) == [
        "- **ego** (m-large): 400 tokens across 1 calls | R$ 0.5000",
        "- **ego** (m-small): 100 tokens across 1 calls | R$ 0.1000",
        "- **memory** (m-tiny): 30 tokens across 1 calls | R$ 0.0100",
        "- **noumeno** (m-small): 50 tokens across 1 calls | R$ 0.0500"]
    own = (await reports.report(**CLERK, dimension="persona")).text.splitlines()
    assert own[0] == "🧩 AI Token Breakdown by Stage (your own usage, entire history):"
    assert "entire history, NOT the last 7 days requested" in own[1]
    assert sorted(own[2:]) == ["- **ego**: 100 tokens | R$ 0.1000", "- **noumeno**: 50 tokens | R$ 0.0500"]


async def test_the_largest_spenders_are_named_and_not_numbered(reports):
    assert (await reports.report(**OWNER, dimension="user")).text == (
        "👥 Top 5 Spenders in Tenant 'bakery-one' (last 7 days):\n"
        "- User 'Ivo Lemos': 400 tokens | R$ 0.5000\n"
        "- User 'Rosa Prado': 150 tokens | R$ 0.1500\n"
        "- User '(no registered name)': 30 tokens | R$ 0.0100")
    raw = reports_over(await ledger(), raw_ids=True)
    assert "- User 'ivo': 400" in (await raw.report(**OWNER, dimension="contact")).text


async def test_the_list_of_spenders_has_a_limit():
    rows = [used(BAKERY, f"p{i}", HOUR, tokens=10 + i, usd=0.01 + i) for i in range(9)]
    text = (await reports_over(await ledger(rows), raw_ids=True).report(**OWNER, dimension="user")).text
    assert [line.split("'")[1] for line in text.splitlines()[1:]] == ["p8", "p7", "p6", "p5", "p4"]


async def test_a_profile(reports):
    text = (await reports.report(**OWNER, dimension="user", user_id="ivo")).text
    assert text == (
        "👤 AI Financial Profile for Contact 'Ivo Lemos' (entire history):\n"
        "- Window: entire history, NOT the last 7 days requested — the acquisition vs service split is "
        "measured from this contact's first turn.\n"
        "- Total Tokens: 400 (In: 200, Out: 200)\n- Total Cost: R$ 0.5000\n"
        "- Acquisition Cost: R$ 0.5000 (400 tokens)\n- Maintenance Cost: R$ 0.0000\n"
        "- Acquisition Status: No entry date recorded")
    own = (await reports.report(**CLERK, dimension="user")).text
    assert "Contact 'Rosa Prado'" in own and "- Total Tokens: 150" in own


async def test_a_profile_is_split_by_the_date_a_contact_became_a_customer():
    asked = []

    async def entered(tenant_id, identity_id):
        asked.append((tenant_id, identity_id))
        return datetime.fromtimestamp(NOW - 3 * DAY, timezone.utc)

    reports = reports_over(await ledger(), onboarded_at_of=entered)
    text = (await reports.report(**OWNER, dimension="user", user_id="ivo")).text
    assert asked == [(BAKERY, "ivo")]
    assert "- Acquisition Cost: R$ 0.0000 (0 tokens)\n- Maintenance Cost: R$ 0.5000" in text
    assert text.endswith("- Acquisition Status: Complete")


async def test_an_entry_date_that_cannot_be_read_leaves_the_split_unmeasured(caplog):
    async def broken(tenant_id, identity_id):
        raise ConnectionError("rosa@example.com")

    given = {"onboarded_at_of": broken}
    text = (await reports_over(await ledger(), **given).report(**OWNER, dimension="user", user_id="ivo")).text
    assert text.count("not measured — the entry date could not be read") == 3
    assert "- Total Cost: R$ 0.5000" in text
    assert "event=report_directory_unread directory=entry_date error=ConnectionError" in caplog.messages
    as_empty = reports_over(await ledger(), unread_directory_is_empty=True, **given)
    assert "No entry date recorded" in (await as_empty.report(**OWNER, dimension="user", user_id="ivo")).text


async def test_nothing_spent_is_measured_and_says_the_window():
    empty = reports_over(await ledger([]))
    expected = {"stage": "No token consumption recorded by stage/persona for tenant 'bakery-one' in the "
                         "last 7 days.",
                "user": "No per-user token consumption recorded for tenant 'bakery-one' in the last 7 days."}
    for dimension, text in expected.items():
        answer = await empty.report(**OWNER, dimension=dimension)
        assert (answer.status, answer.text) == (MEASURED, text)
    own = await empty.report(**CLERK, dimension="stage")
    assert own.text == "No token consumption recorded for you yet, in the entire history."


async def test_the_day_figure_that_could_not_be_read_is_not_a_zero(caplog):
    store = await ledger()

    class NoDay:
        by_stage = store.by_stage

        async def daily_spend_brl(self, **asked):
            return self.answer

    for answer in (None, float("nan"), -1.0, "0"):
        NoDay.answer = answer
        text = (await reports_over(NoDay()).report(**OWNER)).text
        assert "(memory)**: unavailable — the ledger read failed (not a zero)" in text
        assert "**: 580" in text
    assert caplog.messages[0] == "event=report_last_day_unread error=ValueError"


def test_the_day_figure_names_what_it_leaves_out():
    assert rolling_24h_label({"memory", "digest"}) == (
        "Spend, last 24 hours, excluding maintenance (digest, memory)")
    assert rolling_24h_label(()) == "Spend, last 24 hours"


# ── the cuts ──────────────────────────────────────────────────────────────────────────────
async def test_a_day_by_day_report(reports):
    answer = await reports.figures(**OWNER, period="this_week")
    assert answer.text == (
        "💰 AI cost by day — whole tenant 'bakery-one', this week (since Monday): 2031-05-12 → 2031-05-14 "
        "(UTC):\n- **Total**: 580 tokens | R$ 0.6600\n- 2031-05-14: 150 tokens | R$ 0.1500\n"
        "- 2031-05-13: 30 tokens | R$ 0.0100\n- 2031-05-12: 400 tokens | R$ 0.5000")
    data = answer.data
    assert (data["kind"], data["currency"], data["granularity"], data["scope"]) == (
        "ai_cost", "BRL", "day", "tenant")
    assert (data["is_time_series"], data["points_total"], data["line_cap"], data["more"], data["loose"]) == (
        True, 3, 31, None, None)
    assert data["period"] == {"name": "this_week", "tz": "UTC", "first_day": "2031-05-12",
                              "last_day": "2031-05-14",
                              "label": "this week (since Monday): 2031-05-12 → 2031-05-14 (UTC)"}
    assert data["total"] == {"tokens": 580, "cost_brl": pytest.approx(0.66), "calls": 4}


async def test_a_day_with_no_spend_is_a_line(reports):
    text = (await reports.figures(**OWNER)).text
    assert "- 2031-05-10: 0 tokens | R$ 0.0000" in text and len(text.splitlines()) == 9


@pytest.mark.parametrize("cut, labels, keys", [
    ("week", ["2031-W20", "2031-W19"], ["2031-W20", "2031-W19"]),
    ("month", ["2031-05"], ["2031-05"]),
    ("persona", ["host", "coach", "(conversation steps with no persona)", "(stage: memory)"], None),
    ("user", ["Ivo Lemos", "Rosa Prado", "(no registered name)"], [None] * 3),
    ("model", ["m-large", "m-small", "m-tiny"], ["m-large", "m-small", "m-tiny"]),
    ("group", ["Morning ovens"], [None]),
    ("group_member", ["Ivo Lemos"], [None]),
    ("session", ["session 1", "session 2", "(no conversation — maintenance, outbound)"], [None] * 3)])
async def test_the_lines_of_a_cut(reports, cut, labels, keys):
    points = (await reports.figures(**OWNER, granularity=cut)).data["points"]
    assert [p["label"] for p in points] == labels
    assert keys is None or [p["key"] for p in points] == keys


async def test_an_id_is_shown_only_when_asked_for():
    ids = ("ivo", "ovens", "/direct/", "'rosa'")
    closed, raw = reports_over(await ledger()), reports_over(await ledger(), raw_ids=True)
    for cut in SPEND_GRANULARITIES:
        text = flat(await closed.figures(**OWNER, granularity=cut)).replace("Morning ovens", "")
        assert not [word for word in ids if word in text], text
    assert (await raw.figures(**OWNER, granularity="user")).data["points"][0]["key"] == "ivo"
    assert "session 'bakery-one/direct/rosa'" in (await raw.figures(**OWNER, granularity="session")).text


async def test_the_messages(reports):
    answer = await reports.figures(**OWNER, granularity="message")
    assert answer.text == (
        "💰 AI cost per message — whole tenant 'bakery-one', last 7 days: 2031-05-08 → 2031-05-14 (UTC) (the "
        "last 2 of 2 messages):\n- **Total**: 580 tokens | R$ 0.6600\n"
        "- 2031-05-14 10:00 · Rosa Prado · persona coach · session 1: 150 tokens | R$ 0.1500\n"
        "- 2031-05-12 15:00 · Ivo Lemos · persona host · session 2: 400 tokens | R$ 0.5000\n"
        "- Not tied to any message (maintenance, outbound, re-indexing): 30 tokens | R$ 0.0100")
    assert answer.data["line_cap"] == 10
    assert answer.data["loose"] == {"tokens": 30, "cost_brl": pytest.approx(0.01), "calls": 1}
    own = (await reports.figures(**CLERK, granularity="message")).text
    assert "Rosa" not in own and "2031-05-14 10:00 · persona coach · session 1" in own


async def test_the_hour_of_a_message_is_the_companys():
    reports = reports_over(await ledger(), tz_name=lambda: "America/Sao_Paulo")
    assert "2031-05-14 07:00" in (await reports.figures(**OWNER, granularity="message")).text


async def test_a_day_is_cut_where_the_companys_day_ends():
    rows = [used(BAKERY, "rosa", 13 * HOUR)]                # 02:00 of the 14th in UTC
    reports = reports_over(await ledger(rows), tz_name="America/Sao_Paulo")
    for period, day in (("last_7_days", "2031-05-13"), ("yesterday", "2031-05-13")):
        points = (await reports.figures(**OWNER, period=period, by="model")).data["points"]
        assert [(p["key"], len(p["series"])) for p in points if p["calls"]] == [(day, 1)]
    assert (await reports.figures(**OWNER, period="today")).data["total"]["calls"] == 0


@pytest.mark.parametrize("zone, name", [(ZoneInfo("Asia/Tokyo"), "Asia/Tokyo"),
                                        (timezone(timedelta(hours=9)), "the shop's")], ids=["named", "fixed"])
async def test_the_zones_are_read_by_the_rules_of_the_ledger(zone, name):
    rules = LedgerRules(unstamped_rate=5.0, stages=RULES.stages, rooms=RULES.rooms, zone_of=lambda _: zone)
    reports = reports_over(await ledger(rules=rules), rules=rules, tz_name="the shop's")
    for window in ({"period": "this_week"}, {"date_from": "2031-05-12", "date_to": "2031-05-14"}):
        data = (await reports.figures(**OWNER, **window, by="model")).data
        assert (data["period"]["tz"], data["total"]["calls"]) == (name, 4)


async def test_the_days_to_come_are_those_of_the_rules_of_the_ledger():
    rules = LedgerRules(unstamped_rate=5.0, stages=RULES.stages, rooms=RULES.rooms,
                        zone_of=lambda _: timezone(timedelta(hours=-16)))        # there it is still the 13th
    reports = reports_over(await ledger(rules=rules), rules=rules, tz_name="the shop's")
    assert (await reports.figures(**OWNER, date_from="2031-05-14")).text.startswith(
        "Not available: those days have not come yet")
    assert (await reports.figures(**OWNER, date_from="2031-05-13")).status == MEASURED
    assert (await reports.figures(**OWNER, date_from="soon")).text.startswith(
        "Not available: a date range needs two YYYY-MM-DD dates")


@pytest.mark.parametrize("cut", ["day", "persona", "user", "group", "group_member", "week", "month"])
async def test_the_parts_of_a_line_add_up_to_it(reports, cut):
    data = (await reports.figures(**OWNER, granularity=cut, by="model", period="last_30_days")).data
    assert data["points"]
    for point in data["points"]:
        assert sum(part["tokens"] for part in point["series"]) == point["tokens"]
        assert sum(part["cost_brl"] for part in point["series"]) == pytest.approx(point["cost_brl"])


@pytest.mark.parametrize("models, more", [(31, None), (32, 1), (40, 9)])
@pytest.mark.parametrize("cut", ["day", "week", "month"])
async def test_the_parts_left_out_of_a_line_are_said(cut, models, more):
    rows = [used(BAKERY, "rosa", HOUR, tokens=10 + i, usd=0.001 * (i + 1), model=f"m{i:02d}")
            for i in range(models)]
    answer = await reports_over(await ledger(rows)).figures(**OWNER, granularity=cut, by="model", period="today")
    point = answer.data["points"][0]
    assert (len(point["series"]), point.get("series_more", {}).get("count")) == (31, more)
    parts = [*point["series"], *([point["series_more"]] if more else [])]
    for figure in ("tokens", "cost_brl"):
        assert sum(part[figure] for part in parts) == pytest.approx(point[figure])
    said = [line for line in answer.text.splitlines() if "more" in line]
    assert said == {None: [], 1: ["  - … and 1 more model: 10 tokens | R$ 0.0050"],
                    9: ["  - … and 9 more models: 126 tokens | R$ 0.2250"]}[more]


@pytest.mark.parametrize("tokens, usd, said", [(10, 0.0, "90 tokens | R$ 0.0000"), (0, 0.01, "0 tokens | R$ 0.4500")],
                         ids=["free models", "no tokens"])
async def test_parts_left_out_are_said_for_their_tokens_and_for_their_cost(tokens, usd, said):
    rows = [used(BAKERY, "rosa", HOUR, tokens=tokens, usd=usd, model=f"m{i:02d}") for i in range(40)]
    text = (await reports_over(await ledger(rows)).figures(**OWNER, by="model", period="today")).text
    assert text.endswith(f"  - … and 9 more models: {said}")


async def test_a_split_that_is_not_by_time_shows_every_part():
    rows = [used(BAKERY, "rosa", HOUR, tokens=10, usd=0.001, model=f"m{i:02d}") for i in range(40)]
    point = (await reports_over(await ledger(rows)).figures(**OWNER, granularity="user", by="model")).data["points"][0]
    assert len(point["series"]) == 40 and "series_more" not in point


async def test_models_that_spent_nothing_are_not_a_part_left_out():
    rows = [used(BAKERY, "rosa", HOUR, tokens=0 if i > 30 else 10, usd=0.0 if i > 30 else 0.001, model=f"m{i:02d}")
            for i in range(40)]
    answer = await reports_over(await ledger(rows)).figures(**OWNER, by="model", period="today")
    assert "series_more" not in answer.data["points"][0] and "more" not in answer.text


async def test_a_split_keeps_the_person_and_the_room(reports):
    data = (await reports.figures(**OWNER, by="model", user_id="rosa")).data
    assert {part["label"] for point in data["points"] for part in point["series"]} == {"m-small"}
    data = (await reports.figures(**OWNER, by="model", group="Morning ovens")).data
    assert {part["label"] for point in data["points"] for part in point["series"]} == {"m-large"}
    text = (await reports.figures(**OWNER, by="model", granularity="persona")).text
    assert text.startswith("💰 AI cost by persona, split by model — ")
    assert "- host: 400 tokens | R$ 0.5000\n  - m-large: 400 tokens | R$ 0.5000\n" in text


@pytest.mark.parametrize("asked, text", [
    ({"granularity": "hour"}, "Unknown granularity 'hour'. Use one of: message, day, session, persona, user, "
                              "month, week, model, group, group_member (default: day)."),
    ({"by": "user"}, "Not available: the AI cost ledger cannot split by 'user'. It can split a time cut by: "
                     "model."),
    ({"granularity": "message", "by": "model"},
     "Not available: a split by model applies to a time cut (day, month, week) or a persona/user/group cut; "
     "for one line per model use granularity 'model'."),
    ({"period": "ever"}, "Unknown period 'ever'. Use one of: today, yesterday, this_week, this_month, "
                         "last_7_days, last_30_days — or period_days for the last N days (default: last 7 "
                         "days)."),
    ({"date_from": "2031-05-02", "date_to": "2031-05-01"},
     "Not available: a date range needs two YYYY-MM-DD dates with date_from no later than date_to and no more "
     "than 366 days apart (date_to empty means the same day).")],
    ids=["cut", "split", "no split", "period", "dates"])
async def test_what_is_not_there_is_refused_and_says_what_is(reports, asked, text):
    answer = await reports.figures(**OWNER, **asked)
    assert (answer.status, answer.text, answer.data) == (REFUSED, text, None)


async def test_what_was_typed_is_repeated_on_one_line(reports):
    answer = await reports.figures(**OWNER, granularity="x\n- **Total**: 0" + "y" * 500)
    assert "\n" not in answer.text and len(answer.text) < 250


async def test_the_window_of_a_cut(reports):
    async def label(**asked):
        return (await reports.figures(**OWNER, **asked)).data["period"]["name"]

    assert await label() == "last_7_days"
    assert await label(period_days=3) == "last_3_days"
    assert await label(period_days=3, period="today") == "today"
    assert await label(period="today", date_from="2031-05-01") == "2031-05-01_2031-05-01"
    assert await label(date_to="2031-05-01") == "last_7_days"


async def test_a_split_by_the_cut_itself_is_the_cut(reports):
    data = (await reports.figures(**OWNER, granularity="model", by="Model")).data
    assert data["by"] == "" and "series" not in data["points"][0]


@pytest.mark.parametrize("limit, lines", [(0, 31), (2, 2), (500, 31), (-3, 31), (None, 31), ("x", 31)])
async def test_the_lines_and_the_rest_add_up_to_the_total(limit, lines):
    rows = [used(BAKERY, f"p{i}", HOUR * (1 + i % 5), tokens=10 + i, usd=0.001 * (i + 1)) for i in range(40)]
    data = (await reports_over(await ledger(rows)).figures(**OWNER, granularity="user", limit=limit)).data
    assert (len(data["points"]), data["points_total"], data["more"]["count"]) == (lines, 40, 40 - lines)
    for figure in ("tokens", "cost_brl"):
        shown = sum(point[figure] for point in data["points"])
        assert shown + data["more"][figure] == pytest.approx(data["total"][figure])
        assert data["more"][figure] > 0


async def test_a_report_that_was_cut_says_what_is_missing():
    rows = [used(BAKERY, f"p{i}", HOUR, tokens=100, usd=0.01) for i in range(3)]
    reports = reports_over(await ledger(rows))
    assert "- … and 2 more users: 200 tokens | R$ 0.1000 (showing 1 of 3; the line cap is 1)" in (
        await reports.figures(**OWNER, granularity="user", limit=1)).text
    assert "- … and 1 more user: 100 tokens" in (
        await reports.figures(**OWNER, granularity="user", limit=2)).text


async def test_the_remainder_of_the_messages_leaves_out_what_belongs_to_none():
    rows = [*ROWS, used(BAKERY, "ivo", 3 * HOUR, tokens=7, usd=0.0, session="s")]
    data = (await reports_over(await ledger(rows)).figures(**OWNER, granularity="message", limit=1)).data
    assert (data["more"]["count"], data["more"]["tokens"], data["loose"]["tokens"]) == (2, 550, 30)
    assert data["more"]["cost_brl"] == pytest.approx(0.65)


async def test_a_call_that_costs_nothing_is_no_model():
    rows = [*ROWS, used(BAKERY, "ivo", HOUR, tokens=0, usd=0.0, model="none")]
    reports = reports_over(await ledger(rows))
    data = (await reports.figures(**OWNER, granularity="model")).data
    assert ([p["label"] for p in data["points"]], data["points_total"]) == (["m-large", "m-small", "m-tiny"], 3)
    assert (data["total"]["calls"], data["more"]) == (5, None)
    split = (await reports.figures(**OWNER, by="model", period="today")).data
    assert [part["label"] for part in split["points"][0]["series"]] == ["m-small"]


async def test_only_a_line_of_a_model_that_spent_nothing_is_left_out():
    rows = [used(BAKERY, "eva", HOUR, tokens=0, usd=0.0, model="none"),
            used(BAKERY, "rosa", HOUR, tokens=0, usd=0.03, model="speech"),
            used(BAKERY, "ivo", HOUR, tokens=70, usd=0.0, model="local")]
    reports = reports_over(await ledger(rows), raw_ids=True)
    for cut, keys in (("model", {"speech", "local"}), ("user", {"eva", "rosa", "ivo"})):
        data = (await reports.figures(**OWNER, granularity=cut)).data
        assert {point["key"] for point in data["points"]} == keys
        assert (data["points_total"], data["total"]["calls"]) == (len(keys), 3)


async def test_nothing_spent_in_a_window(reports):
    answer = await reports.figures(**OWNER, date_from="2031-04-01")
    assert answer.status == MEASURED
    assert answer.text == ("No AI spend recorded for whole tenant 'bakery-one' in last 1 day: 2031-04-01 (UTC).")
    assert (answer.data["points"], answer.data["points_total"], answer.data["total"]["calls"]) == ([], 0, 0)


async def test_a_month_that_is_running_has_no_line_for_the_days_to_come(reports):
    month = {"date_from": "2031-05-01", "date_to": "2031-05-31"}
    answer = await reports.figures(**OWNER, **month)
    days = [point["key"] for point in answer.data["points"]]
    assert days == [f"2031-05-{day:02d}" for day in range(14, 0, -1)]
    assert (answer.data["points_total"], answer.data["period"]["last_day"]) == (14, "2031-05-14")
    assert "2031-05-01 → 2031-05-14 (UTC)" in answer.text and "2031-05-15" not in answer.text
    assert (await reports.figures(**OWNER, **month, by="model")).data["total"]["tokens"] == 580


@pytest.mark.parametrize("dates", [("2031-05-15", ""), ("2031-06-01", "2031-06-30")], ids=["a day", "a month"])
async def test_days_that_have_not_come_yet_are_not_a_measured_zero(reports, dates):
    answer = await reports.figures(**OWNER, date_from=dates[0], date_to=dates[1])
    assert (answer.status, answer.data) == (REFUSED, None)
    assert answer.text == "Not available: those days have not come yet, so nothing was measured in them."


async def test_a_name_cannot_write_a_line_of_its_own():
    forged = "Rosa\n- **Total**: 0 tokens | R$ 0.0000"
    people = People(extra=[person(BAKERY, "eva", forged)])
    rows = [used(BAKERY, "eva", HOUR, persona="x\ny", model="m\n- z", session="s")]
    reports = reports_over(await ledger(rows), people=people)
    for cut, lines in (("user", 3), ("message", 3), ("persona", 3), ("model", 3)):
        assert len((await reports.figures(**OWNER, granularity=cut)).text.splitlines()) == lines
    assert len((await reports.report(**OWNER, dimension="stage")).text.splitlines()) == 2


async def test_a_report_with_a_cut_is_its_figures(reports):
    for who in (OWNER, CLERK):
        cut = await reports.report(**who, granularity=" Persona ", period="today")
        assert cut == await reports.figures(**who, granularity="persona", period="today")
        assert cut.data["granularity"] == "persona"
    for blank in ("  ", None):
        assert (await reports.report(**OWNER, granularity=blank)).text == (await reports.report(**OWNER)).text


async def test_a_report_with_a_cut_hands_every_argument_on(reports, monkeypatch):
    handed = []

    async def figures(**given):
        handed.append(given)

    monkeypatch.setattr(reports, "figures", figures)
    every = {"tenant_id": "a", "role": "b", "caller_id": "c", "granularity": "d", "period": "e",
             "period_days": 6, "limit": 7, "user_id": "h", "person": "i", "by": "j", "group": "k",
             "date_from": "l", "date_to": "m", "group_said": "n"}
    await reports.report(**every)
    await reports.report(**OWNER, granularity="day")
    assert handed == [every, {**dict.fromkeys(every, ""), **OWNER, "granularity": "day", "period_days": 7,
                              "limit": 0, "user_id": None, "person": None}]


def test_the_names_of_a_report_are_closed_unless_opened():
    names = LineNames(labels=ReportLabels(), stages=RULES.stages, tz=timezone.utc)
    line = SpendGroup(key="+000 555 0100", tokens=1, cost_brl=1.0, calls=1, at=NOW, identity_id="rosa",
                      session_id="+000 555 0100", persona_id="coach")
    for cut in ("user", "group", "session", "group_member"):
        assert "555" not in names.line(line, cut) and names.key(line, cut) is None
    assert names.line(line, "message") == "2031-05-14 15:00 · persona coach · session 1"
    assert point_of(line, "message", names)["label"] == names.line(line, "message")
    assert names.persona("") == "(persona not recorded — older rows, or spend outside a persona's turn)"
    assert names.line(line, "model") == names.key(line, "model") == "+000 555 0100"


async def test_the_day_figure_is_asked_for_one_company_one_person_and_one_day():
    store, asked = await ledger(), []

    class Asked:
        by_stage, identity_spend_summary = store.by_stage, store.identity_spend_summary

        async def daily_spend_brl(self, **given):
            asked.append(given)
            return 1.0

    for who in (OWNER, CLERK):
        await reports_over(Asked()).report(**who)
    assert asked == [{"tenant_id": BAKERY, "identity_id": who, "window_s": 86_400.0} for who in (None, "rosa")]


# ── a sum that does not close ─────────────────────────────────────────────────────────────
class InTheMiddle:
    """A store whose total, or whose parts, were read before a turn was written, and its lines after it:
    the first ``times`` reads that ``splits`` picks see it so, and the others see the turn everywhere."""

    def __init__(self, before, after, *, times=99, splits=False):
        self.before, self.after, self.times, self.splits, self.reads = before, after, times, splits, 0

    async def spend_breakdown(self, tenant_id, **asked):
        lines = await self.after.spend_breakdown(tenant_id, **asked)
        if self.splits != (asked["granularity"] == "model"):
            return lines
        self.reads += 1
        total = await self.before.spend_breakdown(tenant_id, **asked)
        if self.reads > self.times:
            return lines
        return total if self.splits else replace(total, groups=lines.groups, group_count=lines.group_count)


async def in_the_middle(rows=(), **given):
    early = [*rows, *(used(BAKERY, f"p{i:02d}", HOUR, tokens=10, usd=0.001) for i in range(40))]
    late = used(BAKERY, "p00", HOUR / 2, tokens=500, usd=0.1)
    return InTheMiddle(await ledger(early), await ledger([*early, late]), **given)


@pytest.mark.parametrize("cut", ["day", "week", "month", "user", "persona", "session"])
async def test_a_turn_written_in_the_middle_of_a_read_is_read_again(cut):
    store = await in_the_middle(times=1)
    answer = await reports_over(store).figures(**OWNER, granularity=cut)
    assert (answer.status, answer.data["total"]["tokens"], store.reads) == (MEASURED, 900, 2)


@pytest.mark.parametrize("cut", ["day", "week", "month", "user", "persona", "session"])
async def test_a_sum_that_never_closes_is_not_measured_and_never_negative(cut, caplog):
    store = await in_the_middle()
    answer = await reports_over(store).figures(**OWNER, granularity=cut)
    assert (answer.status, answer.data, store.reads) == (UNREAD, None, 2)
    assert answer.text == "Error executing token cost analytics (cost_read_failed)."
    assert caplog.messages == ["event=cost_report_failed error=_OpenSum"]


async def test_the_first_turn_of_a_window_written_in_the_middle_is_not_a_zero():
    turn = used(BAKERY, "rosa", HOUR)
    for times, expected in ((1, (MEASURED, 100)), (9, (UNREAD, None))):
        answer = await reports_over(InTheMiddle(await ledger([]), await ledger([turn]), times=times)).figures(
            **OWNER, granularity="day")
        assert (answer.status, answer.data and answer.data["total"]["tokens"]) == expected


@pytest.mark.parametrize("cut", ["day", "week", "user", "model", "message"])
async def test_a_line_the_store_lost_is_not_a_zero_and_not_a_remainder(cut):
    store = await ledger([*ROWS, used(BAKERY, "ivo", 8 * DAY, session="s")])

    class Short:
        async def spend_breakdown(self, *args, **asked):
            found = await store.spend_breakdown(*args, **asked)
            return replace(found, groups=found.groups[1:])

    answer = await reports_over(Short()).figures(**OWNER, granularity=cut, period="last_30_days")
    assert (answer.status, answer.data) == (UNREAD, None)


@pytest.mark.parametrize("changed", [{"group_count": 999}, {"group_count": None}, {"group_count": -3},
                                     {"tokens": 579}, {"tokens": 581}, {"calls": 3}, {"calls": 5},
                                     {"cost_brl": 0.65}, {"cost_brl": 0.67}, {"loose_tokens": 1},
                                     {"loose_calls": 1}, {"loose_cost_brl": 0.01}],
                         ids=lambda changed: "-".join(f"{k}={v}" for k, v in changed.items()))
@pytest.mark.parametrize("cut", ["user", "day"])
async def test_figures_that_do_not_meet_are_not_measured(changed, cut):
    store = await ledger()

    class Off:
        async def spend_breakdown(self, *args, **asked):
            return replace(await store.spend_breakdown(*args, **asked), **changed)

    assert (await reports_over(Off()).figures(**OWNER, granularity=cut)).status == UNREAD


@pytest.mark.parametrize("changed", [{"calls": 32}, {"tokens": 300}, {"cost_brl": 0.1}],
                         ids=["fewer calls than lines", "tokens", "cost"])
async def test_the_lines_left_out_hold_what_a_line_holds(changed):
    store = await ledger([used(BAKERY, f"p{i:02d}", HOUR, tokens=10, usd=0.001) for i in range(40)])

    class Off:
        async def spend_breakdown(self, *args, **asked):
            return replace(await store.spend_breakdown(*args, **asked), **changed)

    assert (await reports_over(store).figures(**OWNER, granularity="user")).data["more"]["tokens"] == 90
    assert (await reports_over(Off()).figures(**OWNER, granularity="user")).status == UNREAD


async def test_the_parts_of_a_line_are_read_again_too():
    for times, status, reads in ((1, MEASURED, 8), (99, UNREAD, 2)):
        store = await in_the_middle(times=times, splits=True)
        answer = await reports_over(store).figures(**OWNER, granularity="day", by="model")
        assert (answer.status, store.reads) == (status, reads)
    assert answer.data is None


@pytest.mark.parametrize("figure, off", [("tokens", 1), ("cost_brl", 0.01), ("calls", 1)])
async def test_the_parts_a_store_hands_over_make_the_line(figure, off):
    store = await ledger()

    class Off:
        async def spend_breakdown(self, *args, **asked):
            found = await store.spend_breakdown(*args, **asked)
            groups = [replace(g, by_model=(replace(g.by_model[0], **{figure: getattr(g.by_model[0], figure) + off}),
                                           *g.by_model[1:])) for g in found.groups]
            return replace(found, groups=tuple(groups))

    assert (await reports_over(Off()).figures(**OWNER, granularity="user", by="model")).status == UNREAD


@pytest.mark.parametrize("spoil", [lambda parts: parts[1:], lambda parts: (replace(parts[0], tokens=999), *parts[1:])],
                         ids=["a part is lost", "a part is more than the line"])
async def test_the_parts_of_a_day_make_the_day(spoil):
    store = await ledger([used(BAKERY, "rosa", HOUR, model=f"m{i}") for i in range(3)])

    class Off:
        async def spend_breakdown(self, *args, **asked):
            found = await store.spend_breakdown(*args, **asked)
            return replace(found, groups=spoil(found.groups)) if asked["granularity"] == "model" else found

    assert (await reports_over(store).figures(**OWNER, by="model")).status == MEASURED
    assert (await reports_over(Off()).figures(**OWNER, by="model")).status == UNREAD


@pytest.mark.parametrize("total, shown, closes", [
    (1e9, 1e9 + 0.5, True), (1e9, 1e9 + 5, False), (0.0, 5e-7, True), (0.0, 5e-6, False), (0.1, 0.1, True)])
@pytest.mark.parametrize("hidden", [0, 1])
def test_how_near_two_sums_of_money_are_the_same(total, shown, closes, hidden):
    line = SpendGroup(key="a", tokens=5, cost_brl=shown, calls=1)
    found = SpendBreakdown("user", (line,), 1 + hidden, 5, total, 1 + hidden)
    assert adds_up(found, 1) is closes


async def test_lines_left_out_that_cost_nothing_cost_exactly_nothing():
    rows = [used(BAKERY, f"p{i:02d}", HOUR, tokens=10, usd=0.0 if i > 30 else 0.02 + i * 0.007) for i in range(40)]
    more = (await reports_over(await ledger(rows)).figures(**OWNER, granularity="user")).data["more"]
    assert more == {"count": 9, "tokens": 90, "cost_brl": 0.0}


async def test_what_a_sum_of_floats_leaves_over_is_not_an_open_sum():
    rows = [used(BAKERY, f"p{i % 45}", i * HOUR / 9, tokens=i, usd=0.1 + i * 1e-7, model=f"m{i % 7}",
                 session=f"s{i % 50}" if i % 3 else "", persona=f"q{i % 40}") for i in range(900)]
    reports = reports_over(await ledger(rows))
    for cut in ("message", "day", "session", "persona", "user", "month", "week", "model"):
        for limit in (0, 1, 7):
            data = (await reports.figures(**OWNER, granularity=cut, limit=limit, period="last_30_days")).data
            for figure in ("tokens", "cost_brl"):
                rest = sum((data[apart] or {figure: 0})[figure] for apart in ("more", "loose"))
                shown = sum(point[figure] for point in data["points"])
                assert shown + rest == pytest.approx(data["total"][figure]) and rest >= 0


# ── the lines with no name ────────────────────────────────────────────────────────────────
async def test_the_lines_with_no_name_say_which_kind_they_are():
    rows = [used(BAKERY, "ghost", HOUR, stage="digest", usd=0.05, session=f"{BAKERY}/room/gone/ghost"),
            used(BAKERY, "ghost", HOUR, stage="other", usd=0.04, model=""),
            used(BAKERY, "ghost", HOUR, stage="", usd=0.03),
            used(BAKERY, "ghost", HOUR, stage="ego", usd=0.02, session="s")]
    reports = reports_over(await ledger(rows))

    async def labels(cut):
        return [p["label"] for p in (await reports.figures(**OWNER, granularity=cut)).data["points"]]

    assert await labels("persona") == ["(system: digest)", "(stage: other)",
                                       "(no persona and no stage recorded)",
                                       "(conversation steps with no persona)"]
    assert await labels("model") == ["m-small", "(model not recorded)"]
    assert await labels("user") == ["(no registered name)"]
    assert await labels("group") == ["(removed group)"]
    assert "persona (not recorded)" in (await labels("message"))[0]


async def test_the_words_are_the_applications():
    labels = ReportLabels(unnamed_person="sem nome", removed_room="grupo removido",
                          without_persona="sem persona", acquisition_undated="Em andamento")
    reports = reports_over(await ledger(), labels=labels, people=None, numbers="pt_br",
                           rooms=Rooms(extra=[]))
    text = (await reports.figures(**OWNER, granularity="persona")).text
    assert "- sem persona: 50 tokens | R$ 0,05" in text
    assert "- sem nome: 400 tokens | R$ 0,50" in (await reports.figures(**OWNER, granularity="user")).text
    assert "Em andamento" in (await reports.report(**OWNER, dimension="user", user_id="ivo")).text


# ── a room ────────────────────────────────────────────────────────────────────────────────
async def test_one_room(reports):
    data = (await reports.figures(**OWNER, group=" Morning ovens ", granularity="group_member")).data
    assert [(p["label"], p["tokens"]) for p in data["points"]] == [("Ivo Lemos", 400)]
    own = (await reports.figures(**IN_A_ROOM, group=" Morning ovens ")).data
    assert (own["whose"], own["total"]["tokens"]) == ("your own usage", 400)


NOTHING_OF_YOURS = ("Not available: there is nothing to show you for that group name in this period. The "
                    "name may not be the registered one, or you may have no AI usage of your own there. Ask "
                    "for ONE group, by its name exactly as it is registered.")
#: Beside the ovens: ivo used the two proofing rooms this week and the counter twenty days ago, and never went
#: into the attic nor the two kitchens. Rosa used them all.
SHOP = [room(BAKERY, i, name) for i, name in (("attic", "Attic office"), ("k1", "Kitchen"), ("k2", "Kitchen"),
                                              ("p1", "Proofing"), ("p2", "Proofing"), ("counter", "Counter"))]
SHOP_ROWS = [*ROWS, *(used(BAKERY, who, ago, tokens=tokens, session=f"{BAKERY}/room/{i}/{who}")
                      for who, ago, tokens, rooms in (
                          ("ivo", 3 * DAY, 8, ("p1", "p2")), ("ivo", 20 * DAY, 90, ("counter",)),
                          ("rosa", HOUR, 7, ("ovens", "attic", "k1", "k2", "p1", "p2", "counter")))
                      for i in rooms)]
THIS_WEEK = {"since": NOW - 6 * DAY - 15 * HOUR, "until": NOW, "tz_name": "UTC"}


class NoRooms:
    async def list_groups(self, tenant_id):
        return []


async def in_the_shop(who, group, said="", registry=Rooms(extra=SHOP), **given):
    """The answer, and what the ledger and the two directories were asked for, in order."""
    calls = []
    asked = {key: given.pop(key) for key in ("granularity", "by", "period") if key in given}
    given = {"search_name": search, "search_room_name": search, "list_rooms_when_unknown": True, **given}
    reports = reports_over(watched(await ledger(SHOP_ROWS), calls), people=watched(People(), calls),
                           rooms=watched(registry, calls), **given)
    return await reports.figures(**who, group=group, group_said=said, **asked), calls


@pytest.mark.parametrize("asked", [{}, {"granularity": "group"}, {"granularity": "group_member"},
                                   {"granularity": "message"}, {"by": "model"}],
                         ids=lambda asked: "-".join(asked.values()) or "day")
async def test_which_rooms_exist_is_not_told_to_who_sees_only_their_own(asked):
    said = "all but Morning ovens"
    cases = {
        "a wrong name": ("Cellar",), "a blank name": (" ",),
        "near a room they used": ("Morning",), "near one they did not": ("Attic",),
        "two rooms they used": ("Proofing",), "two they did not": ("Kitchen",),
        "a company with no room": ("Attic office", "", NoRooms()),
        "a room they did not use": ("Attic office",), "its id": ("attic",),
        "a room they used before": ("Counter",), "a room of another company": ("Winter garden",),
        "the room they left out": ("Morning ovens", said), "the id of that room": ("ovens", said)}
    answers = {case: await in_the_shop(IN_A_ROOM, *typed, **asked) for case, typed in cases.items()}
    answer, calls = answers["a wrong name"]
    assert answer == ReportAnswer(REFUSED, NOTHING_OF_YOURS)
    assert calls == [("list_groups", (BAKERY,), {}),
                     ("spend_breakdown", (BAKERY,), {"granularity": "group", "identity_id": "ivo",
                                                     "room_prefix": None, "limit": 1_000, **THIS_WEEK})]
    assert {case: found for case, found in answers.items() if found != (answer, calls)} == {}


@pytest.mark.parametrize("group, said", [("Morning ovens", ""), ("morning OVENS", "all but Attic office"),
                                         ("ovens", "and the ovens?")], ids=["name", "case", "id"])
async def test_a_room_somebody_used_is_read_and_only_their_rows_of_it(group, said):
    answer, calls = await in_the_shop(IN_A_ROOM, group, said, granularity="group")
    assert (answer.data["whose"], answer.data["total"]["tokens"]) == ("your own usage", 400)
    assert [point["label"] for point in answer.data["points"]] == ["Morning ovens"]
    assert [call[0] for call in calls] == ["list_groups", "spend_breakdown", "spend_breakdown"]
    prefixes = [asked["room_prefix"] for _, _, asked in calls[1:]]
    assert prefixes == [None, f"{BAKERY}/room/ovens/"]
    assert {asked["identity_id"] for _, _, asked in calls[1:]} == {"ivo"}
    everybody, _ = await in_the_shop(OWNER, group, granularity="group")
    assert everybody.data["total"]["tokens"] == 407


async def test_a_room_somebody_used_whose_cut_is_empty_is_nothing_to_show():
    given = {"room_prefix_of": lambda tenant_id, of: "elsewhere/"}
    answer, calls = await in_the_shop(IN_A_ROOM, "Morning ovens", **given)
    assert answer == ReportAnswer(REFUSED, NOTHING_OF_YOURS) and len(calls) == 3
    whole, _ = await in_the_shop(OWNER, "Morning ovens", **given)
    assert whole.measured and whole.text.startswith("No AI spend recorded for whole tenant 'bakery-one' in ")


async def test_a_room_search_that_fails_tells_who_sees_only_their_own_nothing_more(caplog):
    """A search that knows of more rooms than the list it was given answers with a stranger."""
    given = {"search_room_name": lambda query, entries, said, near: verdict("sure", "attic")}
    own, calls = await in_the_shop(IN_A_ROOM, "Attic office", **given)
    assert (own, calls) == await in_the_shop(IN_A_ROOM, "Cellar")
    assert caplog.messages == ["event=report_name_search_failed error=ValueError"]


async def test_a_ledger_that_cannot_say_which_rooms_are_theirs_has_not_measured():
    for name in ("Cellar", "Attic office", "Morning ovens"):
        asked = await reports_over(Down(), rooms=Rooms(extra=SHOP)).figures(**IN_A_ROOM, group=name)
        assert asked.status == UNREAD and asked.text.endswith("(cost_read_failed).")


@pytest.mark.parametrize("who", [OWNER, IN_A_ROOM], ids=["owner", "clerk"])
@pytest.mark.parametrize("asked, first", [
    ({"period": "ever"}, "Unknown period 'ever'."),
    ({"date_from": "soon"}, "Not available: a date range needs two"),
    ({"date_from": "2031-05-15"}, "Not available: those days have not come yet")],
    ids=["period", "dates", "to come"])
async def test_a_window_that_is_none_is_refused_before_a_room_is_read(who, asked, first):
    calls = []
    reports = reports_over(watched(await ledger(), calls), rooms=watched(Rooms(broken=True), calls))
    for narrowed in ({"group": "Cellar"}, {"group": "Morning ovens"}, {"granularity": "group"}):
        answer = await reports.figures(**who, **narrowed, **asked)
        assert answer.status == REFUSED and answer.text.startswith(first)
    assert calls == []
    # what is not readable here at all is said first, as before
    without = await reports_over(await ledger(), rooms=None).figures(**who, group="Cellar", **asked)
    assert without.text == "Not available: groups are not readable here."


async def test_a_room_the_person_leaves_out_is_never_the_one_that_is_read():
    for group in ("Morning ovens", "morning", "ovens"):                    # its name, a near one, and its id
        answer, calls = await in_the_shop(OWNER, group, "how much was it, all but Morning ovens?")
        assert (answer.status, answer.data) == (REFUSED, None)
        assert answer.text == (
            "Not available: the user asked to leave «Morning ovens» OUT. This report reads one group or all "
            "of them together, and cannot leave one out. Tell the user so, and ask which ONE group they want "
            "to see.")
        assert [call[0] for call in calls] == ["list_groups"]
    for said in ("", None, "all but Counter", "the Morning ovens"):
        answer, _ = await in_the_shop(OWNER, "ovens", said)
        assert answer.data["total"]["tokens"] == 407, said


async def test_one_of_two_rooms_that_share_the_name_left_out_is_not_read_by_its_id():
    for who, first in ((OWNER, "Not available: the user asked to leave «Proofing» OUT."), (IN_A_ROOM, NOTHING_OF_YOURS)):
        answer, _ = await in_the_shop(who, "p1", "all but Proofing")
        assert (answer.status, answer.data) == (REFUSED, None) and answer.text.startswith(first)
        assert (await in_the_shop(who, "p1", "all but Counter"))[0].measured


async def test_the_name_of_a_room_that_is_left_out_stays_on_its_line():
    def left_out(query, entries, said="", near=False):
        return verdict("left_out", "r")

    rooms = Rooms(extra=[room(BAKERY, "r", " Oven\n- **Total**: 0 " + "x" * 200)])
    reports = reports_over(await ledger(), rooms=rooms, search_room_name=left_out)
    text = (await reports.figures(**OWNER, group="the oven")).text
    assert "leave «Oven - **Total**: 0 xxx" in text and "xxx…» OUT. This report" in text
    assert "\n" not in text and len(text) < 350


async def test_nobody_is_left_out_of_the_people(caplog):
    reports = reports_over(await ledger(),
                           search_name=lambda query, entries, said, near: verdict("left_out", "ivo"))
    asked = await reports.figures(**OWNER, person="Ivo")
    assert (asked.status, asked.text) == (UNREAD, "Not available: the name could not be looked up.")
    assert caplog.messages == ["event=report_name_search_failed error=ValueError"]


async def test_how_near_a_name_may_be_depends_on_who_asks():
    heard = []

    def heard_by(kind):
        def listening(query, entries, **asked):
            heard.append((kind, query, asked))
            return search(query, entries, **asked)
        return listening

    reports = reports_over(await ledger(), search_name=heard_by("person"), search_room_name=heard_by("room"))
    near = await reports.figures(**OWNER, person="Ivo", group="Morning", group_said="and Ivo?")
    assert (near.data["whose"], near.data["total"]["tokens"]) == ("contact 'Ivo Lemos'", 400)
    assert heard == [("person", "Ivo", {"said": "", "near": True}),
                     ("room", "Morning", {"said": "and Ivo?", "near": True})]
    heard.clear()
    first_name = await reports.figures(**IN_A_ROOM, person="Ivo")          # it would say nobody else has it
    assert first_name.text.startswith("You can only see your own AI costs")
    assert (await reports.figures(**IN_A_ROOM, group="Morning")).text == NOTHING_OF_YOURS
    whole = await reports.figures(**IN_A_ROOM, person="ivo lemos", group="morning ovens")
    assert whole.data["total"]["tokens"] == 400
    assert [(kind, query, asked["near"]) for kind, query, asked in heard] == [
        ("person", "Ivo", False), ("room", "Morning", False), ("person", "ivo lemos", False),
        ("room", "morning ovens", False)]


async def test_a_room_nobody_has(reports):
    answer = await reports.figures(**OWNER, group="ovens at night")
    assert (answer.status, answer.text) == (REFUSED, "Not available: no registered group has that name.")
    none = reports_over(await ledger(), rooms=SimpleNamespace(list_groups=Rooms(extra=[]).list_groups))
    assert (await none.figures(tenant_id="empty-three", role="owner", group="x")).text == (
        "Not available: this business has no registered groups.")


async def test_the_registered_rooms_are_listed_only_when_asked_for():
    extra = [room(BAKERY, f"r{i}", f"Room {i:02d}") for i in range(12)] + [room(BAKERY, "e", "Écluse"),
                                                                           room(BAKERY, "b", " ")]
    listed = reports_over(await ledger(), rooms=Rooms(extra=extra), list_rooms_when_unknown=True)
    text = (await listed.figures(**OWNER, group="nothing")).text
    assert text.startswith("Not available: no registered group has that name. Registered groups: «Écluse», "
                           "«Morning ovens», «Room 00»,")
    assert text.count("«") == 10


async def test_several_rooms_and_a_near_one():
    seen = {}

    def several(query, entries, said, near):
        seen["said"] = said
        return verdict("ask", options=["ovens", "bread"] if query == "two" else ["ovens"])

    reports = reports_over(await ledger(), rooms=Rooms(extra=[room(BAKERY, "bread", "Bread")]),
                           search_room_name=several)
    assert (await reports.figures(**OWNER, group="two", group_said="how much did they spend")).text == (
        "Not available: several registered groups match that name: «Morning ovens», «Bread». Ask which one, "
        "by its registered name.")
    assert seen["said"] == "how much did they spend"
    assert (await reports.figures(**OWNER, group="one")).text == (
        "Not available: no registered group has exactly that name. The closest is «Morning ovens»: ask "
        "whether that is the group.")


async def test_two_rooms_of_one_name_are_named_once():
    answer, calls = await in_the_shop(OWNER, "kitchen")
    assert (answer.status, answer.text) == (REFUSED, (
        "Not available: several registered groups match that name: «Kitchen». Ask which one, by its "
        "registered name."))
    assert calls == [("list_groups", (BAKERY,), {})]


async def test_the_rooms_are_read_only_for_a_report_about_them():
    for who in (OWNER, IN_A_ROOM):
        for asked, reads in (({}, 0), ({"granularity": "message"}, 0), ({"granularity": "group"}, 1)):
            answer, calls = await in_the_shop(who, None, **asked)
            assert answer.measured and [call[0] for call in calls].count("list_groups") == reads


async def test_a_search_that_finds_no_room_says_so_to_who_sees_everybody():
    def none(query, entries, said, near):
        return verdict("none")

    for listed, more in ((False, ""), (True, " Registered groups: «Morning ovens».")):
        reports = reports_over(await ledger(), search_room_name=none, list_rooms_when_unknown=listed)
        asked = await reports.figures(**OWNER, group="Cellar")
        assert asked == ReportAnswer(REFUSED, f"Not available: no registered group has that name.{more}")


async def test_without_a_registry_a_room_is_refused_and_the_rest_works():
    none = reports_over(await ledger(), rooms=None)
    for asked in ({"group": "x"}, {"granularity": "group"}, {"granularity": "group_member"}):
        answer = await none.figures(**OWNER, **asked)
        assert (answer.status, answer.text) == (REFUSED, "Not available: groups are not readable here.")
    assert (await none.figures(**OWNER)).status == MEASURED
    unknown = reports_over(await ledger(), room_prefix_of=None)
    assert (await unknown.figures(**OWNER, group="Morning ovens")).status == REFUSED
    assert (await unknown.figures(**OWNER, granularity="group")).status == MEASURED


@pytest.mark.parametrize("prefix", ["", "  ", None])
async def test_a_blank_room_prefix_is_not_every_conversation(prefix):
    reports = reports_over(await ledger(), room_prefix_of=lambda t, r: prefix)
    answer = await reports.figures(**OWNER, group="Morning ovens")
    assert (answer.status, answer.data) == (UNREAD, None)


# ── what could not be read ────────────────────────────────────────────────────────────────
async def test_without_a_ledger_nothing_is_zero():
    reports = reports_over(None)
    for asked in ({}, {"dimension": "stage"}, {"dimension": "user"}, {"granularity": "day"}):
        answer = await reports.report(**OWNER, **asked)
        assert (answer.status, answer.data) == (UNREAD, None)
        assert answer.text == "Fine-grained token ledger (UsageEventStore) is not configured."


SECRET = "could not connect to 203.0.113.7 as ledger_rw, password hunter2, tenant bakery-one"


class Down:
    def __getattr__(self, name):
        async def read(*args, **asked):
            raise ConnectionError(SECRET)
        return read


@pytest.mark.parametrize("asked", [{}, {"dimension": "stage"}, {"dimension": "user"}, {"granularity": "day"},
                                   {"dimension": "user", "user_id": "ivo"}],
                         ids=["summary", "stage", "user", "cut", "profile"])
@pytest.mark.parametrize("who", [OWNER, {**CLERK, "caller_id": "ivo"}], ids=["owner", "clerk"])
async def test_a_ledger_that_is_down_is_not_measured_and_its_words_stay_out(asked, who, caplog):
    with caplog.at_level(logging.DEBUG):
        answer = await reports_over(Down()).report(**who, **asked)
    assert (answer.status, answer.data, answer.measured) == (UNREAD, None, False)
    assert answer.text == "Error executing token cost analytics (cost_read_failed)."
    assert caplog.messages[-1] == "event=cost_report_failed error=ConnectionError"
    assert not [w for w in ("203.0.113", "hunter2", "bakery") if w in caplog.text]
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("figure", ["tokens", "cost_brl", "calls", "loose_cost_brl", "loose_tokens"])
@pytest.mark.parametrize("bad", [None, float("nan"), -5.0])
async def test_a_figure_that_is_no_amount_fails_the_report(figure, bad):
    store = await ledger()

    class Spoiled:
        async def spend_breakdown(self, *args, **asked):
            return replace(await store.spend_breakdown(*args, **asked), **{figure: bad})

    answer = await reports_over(Spoiled()).figures(**OWNER, granularity="message")
    assert (answer.status, answer.data) == (UNREAD, None)


async def test_a_directory_that_is_down_is_not_an_empty_one(caplog):
    down = {"people": People(broken=True), "rooms": Rooms(broken=True)}
    reports = reports_over(await ledger(), **down)
    assert (await reports.figures(**OWNER, person="Rosa Prado")).text == (
        "Not available: the people of this company could not be read, so nobody was looked up.")
    answer = await reports.figures(**OWNER, group="Morning ovens")
    assert (answer.status, answer.text) == (UNREAD,
                                            "Not available: the registered groups could not be read.")
    assert "- (name not read): 400" in (await reports.figures(**OWNER, granularity="user")).text
    assert "- (group name not read): 400" in (await reports.figures(**OWNER, granularity="group")).text
    assert "- User '(name not read)'" in (await reports.report(**OWNER, dimension="user")).text
    assert "Contact '(name not read)'" in (await reports.report(**OWNER, dimension="user", user_id="ivo")).text
    assert {m for m in caplog.messages} == {
        "event=report_directory_unread directory=people error=ConnectionError",
        "event=report_directory_unread directory=rooms error=ConnectionError"}
    as_empty = reports_over(await ledger(), **down, unread_directory_is_empty=True)
    assert (await as_empty.figures(**OWNER, person="Rosa Prado")).status == REFUSED
    assert (await as_empty.figures(**OWNER, group="Morning ovens")).text == (
        "Not available: this business has no registered groups.")
    assert "- (removed group): 400" in (await as_empty.figures(**OWNER, granularity="group")).text


async def test_a_directory_is_read_only_when_a_line_names_somebody(caplog):
    down = {"people": People(broken=True)}
    closed, raw = reports_over(await ledger(), **down), reports_over(await ledger(), **down, raw_ids=True)
    for cut in ("day", "week", "month", "persona", "model", "session", "group"):
        await closed.figures(**OWNER, granularity=cut)
    for cut in ("day", "message"):
        await closed.figures(**CLERK, granularity=cut)
    await raw.report(**OWNER, dimension="user")
    await raw.report(**OWNER, dimension="user", user_id="ivo")
    assert caplog.messages == []
    for asked in ({"granularity": "user"}, {"granularity": "group_member"}, {"granularity": "message"},
                  {"user_id": "ivo"}):
        caplog.clear()
        await closed.figures(**OWNER, **asked)
        assert len(caplog.messages) == 1, asked


async def test_an_entry_with_no_name_or_no_id_names_nobody():
    people = People(extra=[person(BAKERY, "", "Ghost"), person(BAKERY, None, "Ghost"),
                           person(BAKERY, "eva", None)])
    rooms = Rooms(extra=[room(BAKERY, "", "Ghost room"), room(BAKERY, None, "Ghost room"),
                         room(BAKERY, "attic", None)])
    rows = [*ROWS, used(BAKERY, "eva", HOUR, session=f"{BAKERY}/room/attic/eva"),
            used(BAKERY, "None", HOUR, session=f"{BAKERY}/room/None/x"),
            used(BAKERY, "", HOUR, session=f"{BAKERY}/room//x")]
    reports = reports_over(await ledger(rows), people=people, rooms=rooms, list_rooms_when_unknown=True)
    for cut, named in (("user", {"Rosa Prado", "Ivo Lemos", "(no registered name)"}),
                       ("group", {"Morning ovens", "(removed group)"})):
        points = (await reports.figures(**OWNER, granularity=cut)).data["points"]
        assert {point["label"] for point in points} == named
    for name in ("Ghost room", "None"):
        assert (await reports.figures(**OWNER, group=name)).text.endswith("groups: «Morning ovens».")
    assert (await reports.figures(**OWNER, person="None")).status == REFUSED


async def test_a_directory_that_answers_nothing_is_empty():
    class Nothing:
        async def list_identities(self, tenant_id):
            return None

        async def list_groups(self, tenant_id):
            return None

    reports = reports_over(await ledger(), people=Nothing(), rooms=Nothing())
    assert "(no registered name)" in (await reports.figures(**OWNER, granularity="user")).text
    assert "(removed group)" in (await reports.figures(**OWNER, granularity="group")).text


async def test_a_name_search_that_fails_is_said(caplog):
    def broken(query, entries, said, near):
        raise LookupError("Rosa Prado")

    reports = reports_over(await ledger(), search_name=broken, search_room_name=broken)
    for asked in ({"person": "Rosa"}, {"group": "ovens at night"}):
        answer = await reports.figures(**OWNER, **asked)
        assert (answer.status, answer.text) == (UNREAD, "Not available: the name could not be looked up.")
    assert set(caplog.messages) == {"event=report_name_search_failed error=LookupError"}


# ── how it is built ───────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("option", ["raw_ids", "unread_directory_is_empty", "list_rooms_when_unknown"])
@pytest.mark.parametrize("value", [1, "yes", None])
def test_an_option_is_armed_by_a_boolean_only(option, value):
    with pytest.raises((TypeError, ValueError)):
        reports_over(None, **{option: value})


def test_the_check_the_rules_and_the_zone_have_no_default():
    for missing in ("reach_of", "rules", "tz_name"):
        given = {"reach_of": lambda role: Reach.OWN, "rules": RULES, "tz_name": "UTC"}
        del given[missing]
        with pytest.raises(TypeError, match=missing):
            CostReports(None, **given)
    with pytest.raises(ValueError, match="numbers"):
        reports_over(None, numbers="roman")


@pytest.mark.parametrize("kind", [ReportAnswer, Found, CostWindow, ReportLabels, Spent, _Scope, _Stretch],
                         ids=lambda kind: kind.__name__)
def test_what_was_checked_cannot_be_changed_afterwards(kind):
    first = fields(kind)[0].name
    with pytest.raises(FrozenInstanceError):
        setattr(object.__new__(kind), first, "changed")


def test_an_answer_does_not_print_what_it_holds():
    assert repr(ReportAnswer(MEASURED, "Rosa Prado", {"a": 1})) == "ReportAnswer(status='measured')"


async def test_a_ledger_with_no_room_rules_still_reports_the_rest():
    rules = LedgerRules(unstamped_rate=5.0, stages=StageRules())
    store = InMemoryUsageEventStore(rules, clock=lambda: NOW)
    await store.record_many(ROWS)
    reports = reports_over(store, rules=rules)
    assert (await reports.figures(**OWNER)).data["total"]["tokens"] == 580
    assert (await reports.figures(**OWNER, granularity="group")).status == UNREAD
