"""One call of a cost tool: which cut, which window, and what a room may read."""

import json
from dataclasses import FrozenInstanceError, fields

import pytest
from reports_world import BAKERY, HOUR, People, ledger, person, reports_over, used

from cogno_meter.reports import (ERROR, OK, PER_PERSON_COST_PRIVATE, AskPolicy, CostQuestion, Reach,
                                 ReportLabels, ToolAnswer, answer_cost_question, reach_of_roles)

REFUSED_IN_ROOM = ToolAnswer(OK, PER_PERSON_COST_PRIVATE, ("group_per_person_refused",))
#: Two people, each in a conversation whose id ends in their number, as it may over a messaging channel.
TALKS = [used(BAKERY, "rosa", HOUR, tokens=150, session=f"{BAKERY}:chat:+000 555 0101"),
         used(BAKERY, "ivo", HOUR, tokens=400, session=f"{BAKERY}:chat:+000 555 0102")]


@pytest.fixture
async def reports():
    return reports_over(await ledger())


async def ask(reports, said="", *, role="owner", caller_id="rosa", in_shared_room=False, policy=AskPolicy(),
              tenant_id=BAKERY, **question):
    return await answer_cost_question(reports, CostQuestion(**question), tenant_id=tenant_id, role=role,
                                      caller_id=caller_id, in_shared_room=in_shared_room, said=said,
                                      policy=policy)


def evidence(answer):
    return dict(e.split("=", 1) if "=" in e else (e, True) for e in answer.evidence)


# ── who may ask, and where ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("role", ["guest", "", None, "OWNER"])
async def test_a_role_that_may_not_see_costs(reports, role):
    assert await ask(reports, role=role) == ToolAnswer(ERROR, "Access denied: staff only.", ("rbac_denied",))


@pytest.mark.parametrize("question", [
    {"granularity": "user"}, {"granularity": "message"}, {"dimension": "profile"}, {"user_id": "ivo"},
    {"person": "Ivo Lemos"}, {"by": "group_member"}, {"said": "custo por usuário"},
    {"said": "custo por conversa"}], ids=lambda q: "-".join(q))
@pytest.mark.parametrize("room", [True, None, 0, "", "no"], ids=["true", "none", "zero", "blank", "no"])
async def test_what_one_person_spent_is_not_said_in_a_room(reports, question, room):
    assert await ask(reports, **question, in_shared_room=room) == REFUSED_IN_ROOM
    in_private = await ask(reports, **question)
    assert in_private.text != PER_PERSON_COST_PRIVATE


@pytest.mark.parametrize("role", ["owner", "manager"])
@pytest.mark.parametrize("question", [
    {"granularity": "session"}, {"dimension": "session"}, {"said": "custo de IA por conversa"},
    {"granularity": "session", "format": "json"}], ids=["granularity", "dimension", "said", "json"])
async def test_a_room_does_not_read_what_a_conversation_cost(question, role):
    reports = reports_over(await ledger(TALKS), raw_ids=True,
                           reach_of=reach_of_roles(everyone={"owner", "manager"}))
    in_room = await ask(reports, role=role, in_shared_room=True, **question)
    in_private = await ask(reports, role=role, **question)
    for told in ("555 0101", "150", "555 0102", "400"):
        assert told in in_private.text and told not in in_room.text
    assert in_room == REFUSED_IN_ROOM


async def test_in_private_what_a_conversation_cost_is_read(reports):
    assert (await ask(reports, "custo por conversa")).text == (
        "💰 AI cost by conversation (session) — whole tenant 'bakery-one', "
        "last 7 days: 2031-05-08 → 2031-05-14 (UTC):\n- **Total**: 580 tokens | R$ 0.6600\n"
        "- session 1: 400 tokens | R$ 0.5000\n- session 2: 150 tokens | R$ 0.1500\n"
        "- (no conversation — maintenance, outbound): 30 tokens | R$ 0.0100")
    assert (await ask(reports, "custo por conversa", role="clerk")).text == (
        "💰 AI cost by conversation (session) — your own usage, last 7 days: 2031-05-08 → 2031-05-14 (UTC):\n"
        "- **Total**: 150 tokens | R$ 0.1500\n- session 1: 150 tokens | R$ 0.1500")


async def test_a_room_hears_about_the_company(reports):
    answer = await ask(reports, "por persona", in_shared_room=True)
    assert "- host: 400 tokens" in answer.text and "rosa" not in answer.text.lower()


async def test_ones_own_total_is_one_persons_cost_too(reports):
    for question in ({}, {"granularity": "persona"}, {"dimension": "stage"}):
        assert await ask(reports, role="clerk", in_shared_room=True, **question) == REFUSED_IN_ROOM
    aloud = await ask(reports, role="clerk", in_shared_room=True, policy=AskPolicy(own_totals_in_rooms=True))
    assert "your own usage" in aloud.text and "150 tokens" in aloud.text
    for cut in ("user", "group_member", "message", "session"):
        still = await ask(reports, role="clerk", in_shared_room=True, granularity=cut,
                          policy=AskPolicy(own_totals_in_rooms=True))
        assert still == REFUSED_IN_ROOM, cut


async def test_who_asks_is_never_the_question(reports):
    answer = await ask(reports, role="clerk", user_id="ivo")
    assert answer.text.startswith("You can only see your own AI costs")
    assert (await ask(reports, role="clerk", caller_id="")).text.startswith("This turn carries no identified")
    assert "**ego**: 100 tokens" in (await ask(reports, role="clerk", dimension="stage")).text


async def test_every_argument_reaches_the_report(reports):
    async def header(**question):
        return (await ask(reports, **question)).text.splitlines()[0]

    assert "whole tenant 'bakery-one', this month: 2031-05-01" in await header(period="this_month")
    assert "contact 'Ivo Lemos', last 7 days" in await header(person="Ivo Lemos")
    assert "contact 'Ivo Lemos', last 7 days" in await header(user_id="ivo")
    assert "by day, split by model — " in await header(by="Model")
    assert ": 2031-05-12 → 2031-05-13 (UTC)" in await header(date_from="2031-05-12", date_to="2031-05-13")


@pytest.mark.parametrize("argument", ["user_id", "person"])
@pytest.mark.parametrize("blank", ["", " ", 0, []], ids=["empty", "space", "zero", "a list"])
async def test_a_person_the_model_left_blank_is_refused_and_not_the_company(reports, argument, blank):
    for question in ({}, {"dimension": "stage"}, {"dimension": "profile"}, {"granularity": "model"}):
        answer = await ask(reports, **question, **{argument: blank})
        assert answer.text.startswith("Not available: the person asked about is blank."), question
        assert "580" not in answer.text
    assert (CostQuestion().user_id, CostQuestion().person) == (None, None)
    assert "**Total**: 580" in (await ask(reports, user_id=None, person=None)).text


# ── which cut ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said, question, cut, decided", [
    ("", {}, "day", "default"), ("", {"granularity": "Persona"}, "persona", "executor"),
    ("", {"granularity": "per_model"}, "model", "executor"),
    ("quanto foi por persona?", {"granularity": "day"}, "persona", "contact_words"),
    ("por dia e por persona", {"granularity": "model"}, "model", "executor"),
    ("", {"dimension": "turn"}, "message", "executor_dimension"),
    ("", {"dimension": "summary"}, "day", "default"),
    ("", {"dimension": "user", "granularity": "week"}, "week", "executor"),
    ("por semana", {"dimension": "profile"}, "week", "contact_words"),
    ("por semana", {"dimension": "budgeting"}, "week", "contact_words")])
async def test_whose_words_choose_the_cut(reports, said, question, cut, decided):
    seen = evidence(await ask(reports, said, **question))
    assert (seen["granularity"], seen["granularity_from"], seen["role"]) == (cut, decided, "owner")


@pytest.mark.parametrize("said, question, period, decided", [
    ("", {}, "days", "default"), ("", {"period_days": 3}, "days", "executor_days"),
    ("", {"period_days": 1}, "days", "executor_days"),
    ("", {"period": "This month"}, "this_month", "executor"), ("", {"period": "hoje"}, "today", "executor"),
    ("e ontem?", {"period": "today"}, "yesterday", "contact_words"),
    ("ontem e hoje", {"period": "this_week"}, "this_week", "executor"),
    ("", {"period": "last_45_days"}, "last_45_days", "executor")])
async def test_whose_words_choose_the_window(reports, said, question, period, decided):
    seen = evidence(await ask(reports, said, **question))
    assert (seen["period"], seen["period_from"]) == (period, decided)


@pytest.mark.parametrize("days, label", [(3, "last 3 days"), (400, "last 366 days"), (-2, "last 7 days"),
                                         ("x", "last 7 days")])
async def test_a_number_of_days(reports, days, label):
    assert f", {label}: " in (await ask(reports, period_days=days)).text


# ── the reports that are not a cut ────────────────────────────────────────────────────────
@pytest.mark.parametrize("dimension", ["stage", " Layer "])
async def test_by_stage(reports, dimension):
    answer = await ask(reports, dimension=dimension, granularity="day")
    assert answer.text.startswith("🧩 AI Token Breakdown by Stage/Persona")
    assert answer.evidence == ("role=owner", f"dim={dimension.strip().lower()}")
    assert "(Tenant: bakery-one, " in answer.text


@pytest.mark.parametrize("named, first", [
    ({"user_id": "ivo"}, "Not available: that report is the whole company's."),
    ({"person": "Ivo Lemos"}, "Not available: that report is the whole company's."),
    ({"person": "Nobody Here"}, "Not available: no one by that name was found.")], ids=["id", "name", "nobody"])
async def test_by_stage_of_one_person_is_refused_and_never_the_companys(reports, named, first):
    answer = await ask(reports, dimension="stage", **named)
    assert answer.text.startswith(first) and answer.evidence == ("role=owner", "dim=stage")
    other = await ask(reports, dimension="stage", role="clerk", **named)
    assert other.text.startswith("You can only see your own AI costs")
    assert "**ego**: 100" in (await ask(reports, dimension="stage", role="clerk", person="Rosa Prado")).text


async def test_a_report_that_is_not_a_cut_is_asked_for_the_group_and_the_days(reports):
    async def text(said="", **question):
        return (await ask(reports, said, **question)).text

    for dimension in ("stage", "profile"):
        for group in ("Morning ovens", "nothing", " "):
            assert (await text(dimension=dimension, group=group)).startswith(
                "Not available: that report cannot be narrowed to one group.")
        assert "today: 2031-05-14 (UTC)" in await text(dimension=dimension, period="Today", period_days=9)
        assert "today: 2031-05-14 (UTC)" in await text("e hoje?", dimension=dimension, period="this_month")
        assert "2031-05-13 → 2031-05-14" in await text(dimension=dimension, date_from="2031-05-13",
                                                       date_to="2031-05-14")
        for gone in ({"period": "ontem"}, {"date_from": "2031-05-13"}):
            assert (await text(dimension=dimension, **gone)).startswith(
                "Not available: that report cannot be narrowed to those days.")
    assert await text(group=" ") == "Not available: no registered group has that name."
    assert "**Total**: 580" in await text(group=None)


async def test_a_profile_of_the_person_who_was_named(reports):
    for named in ({"user_id": "ivo"}, {"person": "Ivo Lemos"}):
        answer = await ask(reports, dimension="profile", **named)
        assert "Profile for Contact 'Ivo Lemos'" in answer.text, named
    assert "Contact 'Ivo Lemos'" in (await ask(reports, dimension="contact", user_id="ivo")).text
    assert (await ask(reports, dimension="contact")).text.startswith("💰 AI cost by user — ")
    assert (await ask(reports, dimension="user", user_id="ivo", granularity="day")).text.startswith("💰")


@pytest.mark.parametrize("days, label", [(0, "last 7 days"), (3, "last 3 days"), (90, "last 30 days"),
                                         (-5, "last 24 hours")])
async def test_the_window_of_a_report_that_is_not_a_cut(reports, days, label):
    assert f", {label}):" in (await ask(reports, dimension="stage", period_days=days)).text


async def test_a_dimension_the_ledger_does_not_have(reports):
    answer = await ask(reports, dimension="Expenses\ncategory", policy=AskPolicy(elsewhere=" Ask the books."))
    assert answer == ToolAnswer(
        OK, "Not available: the AI cost ledger has no 'expenses category' dimension. It records AI tokens and "
        "provider cost per: message, day, session, persona, user, month, week, model, group, group_member; "
        "plus the reports 'stage' and 'profile'. Ask the books.", ("role=owner", "dimension_unavailable"))


# ── the format, and the evidence ──────────────────────────────────────────────────────────
async def test_as_figures(reports):
    answer = await ask(reports, granularity="user", format=" JSON ")
    data = json.loads(answer.text)
    assert answer.evidence[-1] == "format=json"
    assert [sorted(point) for point in data["points"]] == [["calls", "cost_brl", "label", "tokens"]] * 3
    assert "key" in json.loads((await ask(reports, granularity="model", format="json")).text)["points"][0]
    said = await ask(reports_over(await ledger(), people=People(extra=[person(BAKERY, "", "Zé")]),
                                  labels=ReportLabels(unnamed_person="Ninguém")), granularity="user", format="json")
    assert '"label": "Ninguém"' in said.text
    # the ids stay out even of a deployment that prints them
    raw = await ask(reports_over(await ledger(), raw_ids=True), granularity="user", format="json")
    assert "ivo" not in raw.text


async def test_figures_that_were_refused_are_a_sentence(reports):
    answer = await ask(reports, granularity="hour", format="json")
    assert answer.text.startswith("Unknown granularity 'hour'.") and answer.evidence[-1] == "format=json"


async def test_a_format_that_does_not_exist(reports):
    answer = await ask(reports, format="Pie")
    assert answer.text == "Not available: format 'pie'. Use one of: text, json."
    assert answer.evidence == ("role=owner", "format_unavailable")


async def test_the_evidence_repeats_no_words_of_a_model(reports):
    typed = {"granularity": "rosa's", "period": "since rosa came", "by": "rosa", "group": "Morning ovens",
             "person": "Rosa Prado", "date_from": "rosa day", "date_to": "2031-05-01"}
    closed = await ask(reports, **typed)
    assert closed.evidence == (
        "role=owner", "granularity=other", "granularity_from=executor", "period=other",
        "period_from=executor", "by=other", "group_given", "scope_from=person", "window_from=dates")
    raw = await ask(reports, policy=AskPolicy(raw_evidence=True), **typed)
    assert raw.evidence == (
        "role=owner", "granularity=rosa's", "granularity_from=executor", "period=since rosa came",
        "period_from=executor", "by=rosa", "group=Morning ovens", "scope_from=person",
        "window_from=dates:rosa day..2031-05-01")


async def test_the_evidence_of_a_question_that_was_understood(reports):
    assert (await ask(reports)).evidence == (
        "role=owner", "granularity=day", "granularity_from=default", "period=days", "period_from=default")
    seen = (await ask(reports, by="Model", user_id="ivo", person="Rosa", date_from="2031-05-01")).evidence
    assert seen[-3:] == ("by=model", "person_ignored_user_id_wins",
                         "window_from=dates:2031-05-01..2031-05-01")
    assert (await ask(reports, date_from="2031-05-01", date_to="rosa")).evidence[-1] == "window_from=dates"


async def test_the_group_and_what_was_said_reach_the_search():
    seen = {}

    def search(query, entries, said, near):
        from types import SimpleNamespace
        seen.update(query=query, said=said)
        return SimpleNamespace(outcome="sure", chosen=SimpleNamespace(id="ovens"))

    reports = reports_over(await ledger(), search_room_name=search)
    answer = await ask(reports, "quanto gastou o forno da manhã", group="forno")
    assert "400 tokens" in answer.text
    assert seen == {"query": "forno", "said": "quanto gastou o forno da manhã"}


async def test_the_limit_reaches_the_report(reports):
    assert "the line cap is 1" in (await ask(reports, granularity="user", limit=1)).text
    for limit in (-1, "x", None):
        assert "line cap" not in (await ask(reports, granularity="user", limit=limit)).text


def test_a_question_and_an_answer_do_not_print_who_they_are_about():
    question = CostQuestion(user_id="rosa", person="Rosa Prado", group="Morning ovens", granularity="day")
    text = repr(question) + repr(ToolAnswer(OK, "Rosa Prado: 150"))
    assert "osa" not in text and "ovens" not in text and "day" in text


@pytest.mark.parametrize("option", ["own_totals_in_rooms", "raw_evidence"])
def test_a_policy_is_armed_by_a_boolean_only(option):
    with pytest.raises((TypeError, ValueError)):
        AskPolicy(**{option: 1})


@pytest.mark.parametrize("kind", [ToolAnswer, CostQuestion, AskPolicy], ids=lambda kind: kind.__name__)
def test_what_was_checked_cannot_be_changed_afterwards(kind):
    first = fields(kind)[0].name
    with pytest.raises(FrozenInstanceError):
        setattr(object.__new__(kind), first, "changed")


async def test_the_place_has_no_default(reports):
    with pytest.raises(TypeError, match="in_shared_room"):
        await answer_cost_question(reports, CostQuestion(), tenant_id=BAKERY, role="owner", caller_id="rosa")


async def test_a_role_that_reaches_everybody_but_is_unknown_to_the_question_is_the_checks_choice():
    reports = reports_over(await ledger(), reach_of=lambda role: Reach.EVERYONE if role == "x" else None,
                           people=People(extra=[person(BAKERY, "eva", "Eva")]))
    assert (await ask(reports, role="x")).status == OK
    assert (await ask(reports, role="owner")).status == ERROR
