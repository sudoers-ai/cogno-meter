"""Who is charged for a call, how much is recorded, and what a failed write leaves behind."""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import random
from dataclasses import is_dataclass
from decimal import Decimal
from types import SimpleNamespace

import pytest

from cogno_meter import BudgetInputs, Plan, PriceBook, evaluate_budget, ledger
from cogno_meter.ledger import (
    SKILL_KEY_CONVERSATION,
    InMemoryUsageEventStore,
    InMemoryUsageStore,
    LedgerRefused,
    LedgerRules,
    LedgerWrite,
    LedgerWriteError,
    Meter,
    StageRules,
    TurnFacts,
    TurnUsage,
    UsageEvent,
    UsageRecorder,
    absorbed_by_platform,
    record_outbound,
    require_recorder,
)

MONTH = "2031-05"
NOW = 1_936_000_000.0
US = "bakery-one"
THEM = "florist-two"
RULES = LedgerRules(unstamped_rate=4.0)
AS_GIVEN = LedgerRules(unstamped_rate=4.0, unchecked=True)
BOOK = PriceBook.from_mapping({
    "llm": {"cloud:big": {"input": 1.0, "output": 2.0}, "cloud:shadow": {"input": 10.0,
                                                                         "output": 10.0}},
    "embedding": {"cloud:vec": 0.5}})


IDS = itertools.count(1)


def call(stage="answer", tokens_in=1_000_000, tokens_out=0, embedding_tokens=0, model="cloud:big"):
    return SimpleNamespace(stage=stage, model=model, tokens_in=tokens_in, tokens_out=tokens_out,
                           embedding_tokens=embedding_tokens)


def turn(*calls, **more):
    return SimpleNamespace(stage_metrics=list(calls) or [call()], **more)


def row(**changes) -> UsageEvent:
    base = dict(tenant_id=US, period=MONTH, stage="speech", model="cloud:big", modality="llm",
                tokens_in=1_000_000, tokens_out=0, total_tokens=1_000_000,
                usage_id=f"job-{next(IDS)}")
    return UsageEvent(**{**base, **changes})


class Rate:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = 0

    async def today(self):
        self.asked += 1
        answer = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class EachTurnIsNew(Meter):
    """Names every turn it is not given a name for."""

    async def record_turn(self, *args, **kwargs):
        kwargs.setdefault("usage_id", f"turn-{next(IDS)}")
        return await super().record_turn(*args, **kwargs)


class Books:
    """A meter and its two stores."""

    def __init__(self, *, fine=True, rules=RULES, totals=None, events=None, **options):
        self.totals = totals or InMemoryUsageStore(unchecked=rules.unchecked)
        self.fine = events or InMemoryUsageEventStore(rules, clock=lambda: NOW)
        defaults = dict(rules=rules, book=BOOK, embedding_model="cloud:vec", fallback_rate=3.0,
                        period_fn=lambda: MONTH)
        self.meter = EachTurnIsNew(self.totals, events=self.fine if fine else None,
                           **{**defaults, **options})

    async def total(self, scope=US, period=MONTH):
        return (await self.totals.total(scope, period),
                await self.totals.provider_cost_usd(scope, period),
                await self.totals.provider_cost_brl(scope, period))

    async def rows(self, scope=US):
        return [e for e in self.fine._events if e.tenant_id == scope]

    async def empty(self):
        return not self.fine._events and not self.totals._by_key


def refused(call_, *args, **kwargs) -> "tuple[str, str]":
    with pytest.raises(LedgerRefused) as caught:
        call_(*args, **kwargs)
    return caught.value.code, caught.value.field


async def arefused(awaitable) -> "tuple[str, str]":
    with pytest.raises(LedgerRefused) as caught:
        await awaitable
    return caught.value.code, caught.value.field


# ── what has to be decided before anything is recorded ────────────────────────────────────
@pytest.mark.parametrize("missing", ["events", "rules", "book", "embedding_model", "fallback_rate"])
def test_what_decides_an_amount_has_no_default(missing):
    given = dict(events=None, rules=RULES, book=BOOK, embedding_model="cloud:vec", fallback_rate=3.0)
    Meter(InMemoryUsageStore(), **given)
    given.pop(missing)
    with pytest.raises(TypeError, match=missing):
        Meter(InMemoryUsageStore(), **given)


@pytest.mark.parametrize("wrong, code", [
    ({"fallback_rate": 0}, "not_positive"), ({"fallback_rate": math.nan}, "not_finite"),
    ({"embedding_model": " "}, "model_missing"), ({"embedding_model": None}, "model_missing"),
    ({"hard_limit": True}, "no_plan"), ({"hard_limit": "yes"}, "not_a_switch"),
    ({"no_allowance_is_unlimited": 1}, "not_a_switch"), ({"raw_store_errors": None}, "not_a_switch"),
    ({"unknown_for_s": -1.0}, "negative"), ({"unknown_for_s": 86_401.0}, "too_large"),
    ({"unknown_for_s": math.nan}, "not_finite"), ({"unknown_for_s": None}, "not_a_number"),
    ({"platform_stages": {"shadow"}}, "company_missing"),
    ({"platform_stages": "shadow", "platform_tenant": "platform"}, "not_a_collection"),
], ids=lambda v: v if isinstance(v, str) else "-".join(v))
def test_a_meter_that_could_not_keep_its_word_is_not_built(wrong, code):
    assert refused(Books, **wrong)[0] == code


# ── a turn ────────────────────────────────────────────────────────────────────────────────
async def test_a_turn_is_written_to_both_ledgers_once():
    books = Books(fx=Rate(5.0))
    usage = await books.meter.record_turn(
        US, turn(call(tokens_out=500_000, embedding_tokens=2_000_000), call("review")),
        identity_id="rosa", session_id="s1", started_at=NOW - 7)
    assert (usage.billable_tokens, usage.provider_cost_usd, usage.platform_cost_usd) == (
        4_500_000, 4.0, 0)
    assert await books.total() == (4_500_000, 4.0, 20.0)
    rows = await books.rows()
    assert [(e.stage, e.modality, e.total_tokens, e.provider_cost_usd) for e in rows] == [
        ("answer", "llm", 1_500_000, 2.0), ("answer", "embedding", 2_000_000, 1.0),
        ("review", "llm", 1_000_000, 1.0)]
    assert {(e.identity_id, e.session_id, e.created_at, e.fx_usd_brl, e.turn_failed)
            for e in rows} == {("rosa", "s1", NOW - 7, 5.0, False)}
    assert [len(r) for r in usage.stage_rows] == [2, 1] and usage.tool_rows == []
    assert await books.rows(THEM) == []


async def test_the_totals_are_the_sum_of_the_rows_to_the_last_bit():
    rnd = random.Random(7)
    for _ in range(60):
        books = Books(fx=Rate(5 + rnd.random()))
        for _ in range(3):
            await books.meter.record_turn(US, turn(*(
                call(tokens_in=rnd.randint(0, 99_999), tokens_out=rnd.randint(0, 9_999),
                     embedding_tokens=rnd.randint(0, 999)) for _ in range(rnd.randint(0, 5)))))
        tokens, usd, brl = await books.total()
        rows = await books.rows()
        assert tokens == sum(e.total_tokens for e in rows)
        assert usd == pytest.approx(sum(e.provider_cost_usd for e in rows), rel=1e-12)
        assert brl == pytest.approx(sum(e.provider_cost_usd * e.fx_usd_brl for e in rows), rel=1e-12)


async def test_a_turn_that_died_is_charged_the_same_and_says_so():
    well, dead = Books(), Books()
    await well.meter.record_turn(US, turn())
    await dead.meter.record_turn(US, turn(), turn_failed=True)
    assert await well.total() == await dead.total()
    assert [e.turn_failed for e in await dead.rows()] == [True]


async def test_with_no_fine_ledger_the_totals_still_move():
    books = Books(fine=False, extra_events=[tool_rows(row(period=MONTH))])
    usage = await books.meter.record_turn(US, turn())
    assert (usage.billable_tokens, usage.stage_rows, usage.tool_rows) == (2_000_000, [], [])
    assert await books.total() == (2_000_000, 2.0, 6.0)                    # the fallback rate
    assert books.fine._events == []
    rated = Books(fine=False, fx=Rate(5.0))
    await rated.meter.record_turn(US, turn())
    assert (await rated.total())[2] == 5.0


async def test_metrics_that_can_be_read_only_once_are_not_lost():
    books = Books()
    await books.meter.record_turn(US, SimpleNamespace(stage_metrics=iter([call(), call()])))
    assert (await books.total())[0] == 2_000_000 and len(await books.rows()) == 2


# ── who pays ──────────────────────────────────────────────────────────────────────────────
SHADOW = dict(platform_stages={"shadow"}, platform_tenant="platform")


async def test_what_the_platform_absorbs_is_on_nobodys_bill():
    books = Books(fx=Rate(5.0), **SHADOW)
    usage = await books.meter.record_turn(
        US, turn(call(), call("shadow", model="cloud:shadow", embedding_tokens=1_000_000)),
        identity_id="rosa")
    assert (usage.billable_tokens, usage.provider_cost_usd, usage.platform_cost_usd) == (
        1_000_000, 1.0, 10.5)
    assert TurnUsage(1, 0.5).platform_cost_usd == 0.0                      # nothing absorbed
    assert await books.total() == (1_000_000, 1.0, 5.0)
    assert await books.total("platform") == (0, 0.0, 0.0)
    assert [(e.identity_id, e.stage) for e in await books.rows("platform")] == [(US, "shadow")] * 2
    assert [e.identity_id for e in await books.rows()] == ["rosa"]
    assert [e.tenant_id for e in usage.stage_rows[1]] == ["platform"] * 2


async def test_the_platforms_own_turn_is_charged_the_same_in_both_currencies():
    books = Books(fx=Rate(5.0), **SHADOW)
    await books.meter.record_turn("platform", turn(call(), call("shadow", model="cloud:shadow")))
    assert await books.total("platform") == (1_000_000, 1.0, 5.0)


async def test_with_no_platform_stages_the_company_pays_for_everything():
    books = Books()
    await books.meter.record_turn(US, turn(call(), call("shadow")))
    assert (await books.total())[0] == 2_000_000


# ── the rows a tool spent ─────────────────────────────────────────────────────────────────
def tool_rows(*rows):
    asked = []

    def produce(ctx, **given):
        asked.append(given)
        return rows
    produce.asked = asked
    return produce


async def test_what_a_tool_spent_is_on_the_same_bill():
    lookup = tool_rows(row(stage="tool:lookup", model="cloud:vec", modality="embedding",
                           total_tokens=1_000_000))
    search = tool_rows(row(stage="tool:search", model="web", modality="tool_call", tokens_in=0,
                           total_tokens=0, provider_cost_usd=0.25))
    books = Books(extra_events=[lookup, search])
    usage = await books.meter.record_turn(US, turn(), identity_id="rosa", session_id="s1",
                                          started_at=NOW - 3)
    assert lookup.asked == search.asked == [
        {"tenant_id": US, "period": MONTH, "identity_id": "rosa", "session_id": "s1"}]
    assert (usage.billable_tokens, usage.provider_cost_usd) == (2_000_000, 1.75)
    assert await books.total() == (2_000_000, 1.75, 7.0)
    assert [(e.stage, e.provider_cost_usd, e.created_at) for e in usage.tool_rows] == [
        ("tool:lookup", 0.5, NOW - 3), ("tool:search", 0.25, NOW - 3)]
    assert len(await books.rows()) == 3


async def test_what_is_priced_by_the_token_is_added_before_what_is_priced_by_the_call():
    """The order is part of the amount: the last digit of a sum of fractions depends on it."""
    searched = row(modality="tool_call", tokens_in=0, total_tokens=0, provider_cost_usd=0.1)
    embedded = row(modality="embedding", model="cloud:vec", tokens_in=1_200_000)
    books = Books(extra_events=[tool_rows(searched, embedded)])
    usage = await books.meter.record_turn(US, turn(call(tokens_in=100_000)))
    assert usage.provider_cost_usd == (0.1 + 0.6) + 0.1 != (0.1 + 0.1) + 0.6


@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "as-given"])
@pytest.mark.parametrize("wrong, code", [({"tenant_id": THEM}, "other_company"),
                                         ({"period": "2031-04"}, "other_period")],
                         ids=["company", "period"])
async def test_a_tool_cannot_charge_another_company_or_another_month(wrong, code, rules):
    books = Books(rules=rules, extra_events=[tool_rows(row()), tool_rows(row(**wrong))])
    assert (await arefused(books.meter.record_turn(US, turn())))[0] == code
    assert await books.empty()


# ── labels ────────────────────────────────────────────────────────────────────────────────
async def test_every_row_of_a_turn_carries_its_labels():
    origins = {"cloud:big": "tenant", "cloud:vec": None}
    facts = TurnFacts(persona_id="host", is_lean=True, tools=["heat", "count", "heat"],
                      key_origin=origins.get)
    books = Books(facts_of=lambda ctx: facts, skill_of=lambda tool: f"skill-{tool}",
                  extra_events=[tool_rows(row(modality="tool_call", model="web", key_origin="own"))])
    await books.meter.record_turn(US, turn(call(embedding_tokens=5)))
    big, vec, web = await books.rows()
    assert {e.persona_id for e in (big, vec, web)} == {"host"}
    assert {e.skills for e in (big, vec, web)} == {"skill-count\x1fskill-heat"}
    assert (big.key_origin, vec.key_origin, web.key_origin) == ("tenant", None, "own")
    assert (big.is_lean, vec.is_lean) == (True, True)


async def test_a_turn_with_no_tools_is_not_a_turn_nobody_asked_about():
    for tools, key in (([], SKILL_KEY_CONVERSATION), (None, "")):
        books = Books(facts_of=lambda ctx: TurnFacts(persona_id=None, tools=tools))
        await books.meter.record_turn(US, turn())
        assert [(e.skills, e.persona_id) for e in await books.rows()] == [(key, "")]
    plain = Books()
    await plain.meter.record_turn(US, turn())
    assert [(e.persona_id, e.key_origin, e.skills, e.is_lean, e.turn_failed, e.created_at)
            for e in await plain.rows()] == [("", None, "", False, False, NOW)]


async def test_a_turn_with_nothing_to_say_leaves_a_tools_row_as_it_came():
    said = dict(persona_id="courier", skills="routes", key_origin="own", created_at=NOW - 50)
    books = Books(extra_events=[tool_rows(row(**said))])
    await books.meter.record_turn(US, turn())
    _, kept = await books.rows()
    assert {name: getattr(kept, name) for name in said} == said


def explode(*_args, **_kwargs):
    raise RuntimeError("driver said: password=hunter2")


@pytest.mark.parametrize("options, error", [
    ({"facts_of": explode}, "RuntimeError"),
    ({"facts_of": lambda ctx: {"persona_id": "host"}}, "TypeError"),
    ({"facts_of": lambda ctx: TurnFacts(tools=["x"]), "skill_of": explode}, "RuntimeError"),
    ({"facts_of": lambda ctx: TurnFacts(key_origin=explode)}, "RuntimeError")],
    ids=["facts", "not-facts", "skill", "origin"])
async def test_a_label_that_cannot_be_read_never_costs_a_row(options, error, caplog):
    books = Books(**options)
    await books.meter.record_turn(US, turn())
    assert (await books.total())[0] == 1_000_000
    assert [(e.skills, e.key_origin, e.persona_id) for e in await books.rows()] == [("", None, "")]
    assert caplog.messages == [f"event=ledger_labels_unread error={error}"]


async def test_one_label_that_fails_does_not_take_the_others():
    books = Books(skill_of=explode, facts_of=lambda ctx: TurnFacts(
        persona_id="host", tools=["x"], key_origin=lambda m: explode() if "vec" in m else "tenant"))
    await books.meter.record_turn(US, turn(call(embedding_tokens=5)))
    assert [(e.persona_id, e.key_origin) for e in await books.rows()] == [
        ("host", "tenant"), ("host", None)]


# ── the rate ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("answer, stamped, brl", [
    (5.5, 5.5, 5.5), (Decimal("5.5"), 5.5, 5.5), (0, 0.0, 4.0), (None, 0.0, 4.0),
    (math.nan, 0.0, 4.0), (math.inf, 0.0, 4.0), (-5.0, 0.0, 4.0), (True, 0.0, 4.0),
    ("5.5", 0.0, 4.0), (RuntimeError("password=hunter2"), 0.0, 4.0)],
    ids=["rate", "decimal", "zero", "none", "nan", "inf", "negative", "true", "text", "raises"])
async def test_a_rate_that_is_no_rate_is_never_stamped_and_never_loses_the_row(
        answer, stamped, brl, caplog):
    books = Books(fx=Rate(answer))
    await books.meter.record_turn(US, turn())
    assert [e.fx_usd_brl for e in await books.rows()] == [stamped]
    assert (await books.total())[2] == brl
    outside = Books(fx=Rate(answer))
    await outside.meter.record_events([row()], tenant_id=US)
    assert (await outside.total())[2] == brl
    assert "hunter2" not in caplog.text
    # No answer is no news; an answer that is no rate is told.
    assert ("event=ledger_rate_" in caplog.text) is (bool(answer) and stamped == 0.0)


async def test_a_rate_is_asked_for_once_and_only_when_there_is_something_to_convert(caplog):
    rate = Rate(5.0)
    books, blind = Books(fx=rate), Books(fine=False, fx=rate)
    await books.meter.record_events([], tenant_id=US)
    await books.meter.record_unbilled_events([], tenant_id=US)
    await blind.meter.record_unbilled_events([row()], tenant_id=US)
    assert rate.asked == 0
    await books.meter.record_turn(US, turn(call(), call()))
    await books.meter.record_events([row(), row()], tenant_id=US)
    assert rate.asked == 2
    await Books().meter.record_turn(US, turn(), started_at=None)           # nobody to ask
    assert not caplog.records


async def test_taken_as_given_no_rate_is_still_no_rate():
    books = Books(rules=AS_GIVEN, fx=Rate(None))
    await books.meter.record_turn(US, turn(), started_at=None)
    assert [(e.fx_usd_brl, e.created_at) for e in await books.rows()] == [(0.0, NOW)]
    assert (await books.total())[2] == 4.0


async def test_with_no_fine_ledger_a_bad_rate_falls_to_the_named_one():
    books = Books(fine=False, fx=Rate(math.nan))
    await books.meter.record_turn(US, turn())
    assert (await books.total())[2] == 3.0


# ── usage outside a turn ──────────────────────────────────────────────────────────────────
async def test_a_row_is_priced_by_the_meter_and_not_by_whoever_spent():
    books = Books(fx=Rate(5.0))
    wrote = await books.meter.record_events(
        iter([row(provider_cost_usd=99.0), row(period="2031-04")]), tenant_id=US)
    assert wrote == LedgerWrite(totals=((US, MONTH), (US, "2031-04")), rows=2)
    assert await books.total() == (1_000_000, 1.0, 5.0)
    assert await books.total(period="2031-04") == (1_000_000, 1.0, 5.0)
    assert [e.provider_cost_usd for e in await books.rows()] == [1.0, 1.0]
    assert await books.meter.record_events([], tenant_id=US) == LedgerWrite()


@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "as-given"])
async def test_a_row_of_another_company_refuses_them_all(rules):
    books = Books(rules=rules)
    for write in (books.meter.record_events, books.meter.record_unbilled_events):
        with pytest.raises(TypeError, match="tenant_id"):
            await write([row()])
        assert await arefused(write([row(), row(tenant_id=THEM)], tenant_id=US)) == (
            "other_company", "tenant_id")
        for nobody in ("", None, " "):
            assert await arefused(write([row()], tenant_id=nobody)) == (
                "company_missing", "tenant_id")
    assert await books.empty()


async def test_rows_of_several_companies_are_asked_for_by_name():
    books = Books()
    wrote = await books.meter.record_mixed_events([row(), row(tenant_id=THEM, tokens_in=5,
                                                              total_tokens=5), row()])
    assert wrote == LedgerWrite(totals=((US, MONTH), (THEM, MONTH)), rows=3)
    assert await books.total() == (2_000_000, 2.0, 8.0)
    assert await books.total(THEM) == (5, 5e-06, 2e-05)
    assert await arefused(books.meter.record_mixed_events([row(tenant_id="")])) == (
        "company_missing", "tenant_id")


async def test_unbilled_usage_is_counted_and_on_no_bill():
    books = Books(fx=Rate(5.0))
    mine = absorbed_by_platform([row()], platform_tenant="platform")
    assert await books.meter.record_unbilled_events(mine, tenant_id="platform") == LedgerWrite(
        rows=1)
    assert books.totals._by_key == {}
    ((kept),) = await books.rows("platform")
    assert (kept.identity_id, kept.provider_cost_usd, kept.fx_usd_brl) == (US, 1.0, 5.0)


async def test_unbilled_usage_with_nowhere_to_go_says_nothing_was_written():
    books = Books(fine=False)
    assert await books.meter.record_unbilled_events([row()], tenant_id=US) == LedgerWrite(rows=0)
    assert await books.meter.record_events([row()], tenant_id=US) == LedgerWrite(
        totals=((US, MONTH),), rows=0)


# ── amounts that are no amounts ───────────────────────────────────────────────────────────
BAD = [math.nan, math.inf, -1, True, 10 ** 30]
BAD_IDS = ["nan", "inf", "negative", "true", "huge"]


@pytest.mark.parametrize("value", BAD, ids=BAD_IDS)
@pytest.mark.parametrize("column", ["tokens_in", "total_tokens", "provider_cost_usd", "created_at"])
async def test_a_bad_amount_writes_nothing_anywhere(column, value):
    books = Books()
    batch = [row(), row(**{column: value})]
    for write in (books.meter.record_events(batch, tenant_id=US),
                  books.meter.record_mixed_events(batch),
                  books.meter.record_unbilled_events(batch, tenant_id=US)):
        assert (await arefused(write))[1] == column
    assert [e.provider_cost_usd for e in batch[:1]] == [0.0]               # not even priced
    assert await books.empty()


@pytest.mark.parametrize("value", BAD, ids=BAD_IDS)
async def test_a_bad_count_in_a_turn_writes_none_of_it(value):
    books = Books()
    await arefused(books.meter.record_turn(US, turn(call(), call(tokens_in=value))))
    assert await arefused(books.meter.record_turn(US, turn(), started_at=value)) != ()
    assert await books.empty()


async def test_a_call_whose_sum_is_absurd_does_not_move_the_total_first():
    """Each count fits a row and their sum does not: found before the total, not after it."""
    books = Books()
    most = 2 ** 31 - 1
    assert await arefused(books.meter.record_turn(US, turn(call(tokens_in=most, tokens_out=1)))) == (
        "too_large", "total_tokens")
    assert await books.empty()


@pytest.mark.parametrize("who", ["", " ", None])
async def test_a_turn_of_nobody_is_not_written(who):
    books = Books()
    assert await arefused(books.meter.record_turn(who, turn())) == ("company_missing", "tenant_id")
    assert await arefused(books.meter.bill(who, Plan("p", 1, 1.0))) == ("company_missing", "scope")
    assert await books.empty()


async def test_a_turn_with_no_period_is_not_written():
    books = Books(period_fn=lambda: "")
    assert await arefused(books.meter.record_turn(US, SimpleNamespace(stage_metrics=[]))) == (
        "period_missing", "period")
    assert await books.empty()


async def test_a_book_that_prices_with_no_number_writes_nothing():
    broken = PriceBook.from_mapping({"llm": {"cloud:big": {"input": 1.0, "output": 0.0}}})
    broken.rates["llm"]["cloud:big"]["input"] = math.nan                   # after it was checked
    for books in (Books(book=broken), Books(book=broken, rules=AS_GIVEN)):
        assert await arefused(books.meter.record_turn(US, turn())) == (
            "not_finite", "provider_cost_usd")
        assert await arefused(books.meter.record_events([row()], tenant_id=US)) == (
            "not_finite", "provider_cost_usd")
        assert await books.empty()


@pytest.mark.parametrize("bad", [-1_000_000, math.nan, math.inf, True],
                         ids=["negative", "nan", "inf", "true"])
async def test_taken_as_given_what_is_no_amount_is_never_added(bad):
    books = Books(rules=AS_GIVEN)
    assert (await arefused(books.meter.record_turn(US, turn(call(tokens_in=bad)))))[1] == "tokens_in"
    assert (await arefused(books.meter.record_events(
        [row(), row(total_tokens=bad)], tenant_id=US)))[1] == "total_tokens"
    assert await books.empty()


@pytest.mark.parametrize("bad", [-2.0, math.nan, math.inf, True], ids=["negative", "nan", "inf", "true"])
async def test_taken_as_given_a_rate_that_is_none_converts_nothing(bad, caplog):
    books = Books(rules=AS_GIVEN, fx=Rate(bad))
    await books.meter.record_turn(US, turn())
    tokens, usd, brl_ = await books.total()
    assert (tokens, usd) == (1_000_000, 1.0) and brl_ == usd * AS_GIVEN.unstamped_rate
    assert "event=ledger_rate_refused" in caplog.text


async def test_taken_as_given_the_company_the_period_and_the_instant_go_in():
    books = Books(rules=AS_GIVEN)
    await books.meter.record_turn(US, turn(call(tokens_in=1_000_000)), started_at=-5.0)
    await books.meter.record_events([row(period="", tokens_in=3, total_tokens=3)], tenant_id=US)
    assert (await books.total())[0] == 1_000_003                            # the blank period's
    blank = Books(rules=AS_GIVEN, period_fn=lambda: "")
    await blank.meter.record_turn("", turn())
    assert (await blank.total("", ""))[0] == 1_000_000


# ── a write that fails ────────────────────────────────────────────────────────────────────
class Totals(InMemoryUsageStore):
    def __init__(self, fail_at):
        super().__init__()
        self.calls, self.fail_at = 0, fail_at

    async def add_once(self, *args, **kwargs):
        self.calls += 1
        if self.calls == self.fail_at:
            raise OSError("could not reach postgres://owner:hunter2@db")
        await super().add_once(*args, **kwargs)


class Fine(InMemoryUsageEventStore):
    error: BaseException = ConnectionError("could not reach postgres://owner:hunter2@db")

    async def record_many(self, events):
        raise self.error


class NotEvenAsync(InMemoryUsageStore):
    def add_once(self, *args, **kwargs):                                   # type: ignore[override]
        raise OSError("hunter2")


async def test_a_turn_whose_rows_were_lost_says_the_total_already_moved(caplog):
    books = Books(events=Fine(RULES))
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(call(), call()))
    err = caught.value
    assert (err.failed, err.totals_written, err.rows_missing, err.error_class) == (
        "rows", ((US, MONTH),), 2, "ConnectionError")
    assert not err.nothing_written and (await books.total())[0] == 2_000_000
    assert ("event=ledger_write_failed failed=rows totals_written=1 rows_missing=2 "
            "error=ConnectionError") in caplog.text
    assert "hunter2" not in f"{err}{err!r}{caplog.text}"
    assert err.__cause__ is None and err.__context__ is None


@pytest.mark.parametrize("totals", [Totals(1), NotEvenAsync()], ids=["async", "sync"])
async def test_a_turn_whose_total_was_lost_wrote_nothing(totals):
    books = Books(totals=totals)
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn())
    assert (caught.value.failed, caught.value.nothing_written, caught.value.rows_missing) == (
        "totals", True, 1)
    assert await books.empty()


async def test_a_batch_that_stops_half_way_says_how_far_it_got():
    books = Books(totals=Totals(2))
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_mixed_events([row(), row(tenant_id=THEM), row(period="2031-04")])
    assert (caught.value.failed, caught.value.totals_written, caught.value.rows_missing) == (
        "totals", ((US, MONTH),), 3)
    assert (await books.total())[0] == 1_000_000 and (await books.total(THEM))[0] == 0
    assert books.fine._events == []


async def test_the_rows_that_were_not_written_come_back():
    books = Books(events=Fine(RULES), fx=Rate(6.0), clock=lambda: NOW)
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(call(), call(stage="plan")), identity_id="rosa",
                                      session_id="s1")
    lost = caught.value.rows
    assert [(e.stage, e.identity_id, e.provider_cost_usd, e.fx_usd_brl, e.created_at) for e in lost] == [
        ("answer", "rosa", 1.0, 6.0, NOW), ("plan", "rosa", 1.0, 6.0, NOW)]
    assert "rosa" not in f"{caught.value}{caught.value!r}"
    # The totals count them already, so only the fine ledger is still owed them.
    books.fine.__class__ = InMemoryUsageEventStore
    await books.meter.record_unbilled_events(lost, tenant_id=US)
    assert len(await books.rows()) == 2 and (await books.total())[0] == 2_000_000


# ── the same usage, reported again ────────────────────────────────────────────────────────
def loses_the_answer(store, write, times=1):
    """The write goes through, and the connection is gone before the store can say so."""
    real, left = getattr(store, write), [times]

    async def commits_and_raises(*args, **kwargs):
        await real(*args, **kwargs)
        if left[0]:
            left[0] -= 1
            raise ConnectionError("could not reach postgres://owner:hunter2@db")
    setattr(store, write, commits_and_raises)


@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "unchecked"])
@pytest.mark.parametrize("ledger_, write", [("totals", "add_once"), ("fine", "record_many")],
                         ids=["totals", "rows"])
async def test_a_turn_reported_again_is_counted_once(ledger_, write, rules):
    """A million tokens. The answer to the write is lost, the call is made again, and then the message
    is delivered twice."""
    books = Books(rules=rules)
    loses_the_answer(getattr(books, ledger_), write)
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert caught.value.repeatable
    for _ in range(3):
        again = await books.meter.record_turn(US, turn(), usage_id="run-1")
        assert (again.billable_tokens, again.provider_cost_usd) == (1_000_000, 1.0)
    assert await books.total() == (1_000_000, 1.0, 4.0) and len(await books.rows()) == 1
    assert await books.meter.daily_tokens(tenant_id=US) == 1_000_000       # and the day is known
    await books.meter.record_turn(US, turn(), usage_id="run-2")            # it ran again: it spent again
    assert (await books.total())[0] == 2_000_000


@pytest.mark.parametrize("record", ["record_events", "record_unbilled_events", "record_mixed_events"])
async def test_rows_reported_again_are_counted_once(record):
    books = Books()
    write = "record_many" if record == "record_unbilled_events" else "add_once"
    loses_the_answer(books.fine if write == "record_many" else books.totals, write)
    company = {} if record == "record_mixed_events" else {"tenant_id": US}
    done = [row(usage_id="job-a", stage="speech"), row(usage_id="job-b", stage="vision")]
    with pytest.raises(LedgerWriteError):
        await getattr(books.meter, record)(done, **company)
    for again in (done, done[:1], [*done, row(usage_id="job-c")]):         # whole, in part, with more
        await getattr(books.meter, record)(again, **company)
    assert (await books.total())[0] == (0 if record == "record_unbilled_events" else 3_000_000)
    assert sorted(e.usage_id for e in await books.rows()) == ["job-a", "job-b", "job-c"]


async def test_the_rows_that_came_back_can_go_through_either_door():
    books = Books(totals=Totals(1))
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(call(), call(stage="plan")), usage_id="run-1")
    await books.meter.record_events(caught.value.rows, tenant_id=US)
    await books.meter.record_turn(US, turn(call(), call(stage="plan")), usage_id="run-1")
    assert (await books.total())[0] == 2_000_000 and len(await books.rows()) == 2


async def test_a_turn_reported_again_after_the_month_ended_stays_in_its_month():
    month = [MONTH]
    books = Books(period_fn=lambda: month[0])
    await books.meter.record_turn(US, turn(), usage_id="run-1")
    month[0] = "2031-06"
    await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert ((await books.total())[0], (await books.total(period="2031-06"))[0]) == (1_000_000, 0)


async def test_work_done_twice_under_one_id_is_refused_and_not_dropped():
    """The message was executed again and spent something else: no ledger may swallow that."""
    books = Books()
    await books.meter.record_turn(US, turn(), usage_id="message-9")
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(call(tokens_in=3_000_000)), usage_id="message-9")
    assert (caught.value.error_class, caught.value.rows[0].total_tokens) == ("LedgerRefused", 3_000_000)
    assert not caught.value.repeatable                                     # it would be refused again
    assert (await books.total())[0] == 1_000_000
    assert await books.meter.daily_tokens(tenant_id=US) is None            # said, and stricter


@pytest.mark.parametrize("rules", [RULES, AS_GIVEN], ids=["checked", "unchecked"])
@pytest.mark.parametrize("nameless", ["", "  ", None, 7], ids=["empty", "blank", "none", "number"])
async def test_usage_with_no_id_is_refused(nameless, rules):
    books, missing = Books(rules=rules), ("usage_id_missing", "usage_id")
    assert await arefused(books.meter.record_turn(US, turn(), usage_id=nameless)) == missing
    rows = [row(), row(usage_id=nameless)]
    assert await arefused(books.meter.record_events(rows, tenant_id=US)) == missing
    assert await arefused(books.meter.record_unbilled_events(rows, tenant_id=US)) == missing
    assert await arefused(books.meter.record_mixed_events(rows)) == missing
    assert await books.empty()


async def test_counting_usage_with_no_id_is_an_option():
    books = Books(unidentified_writes=True)
    loses_the_answer(books.totals, "add")
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_turn(US, turn(), usage_id="")
    assert not caught.value.repeatable
    await books.meter.record_turn(US, turn(), usage_id="")
    await books.meter.record_events([row(usage_id="")], tenant_id=US)
    assert (await books.total())[0] == 3_000_000                           # the first one, twice
    for almost in (1, "yes", None):
        assert refused(Books, unidentified_writes=almost) == ("not_a_switch", "unidentified_writes")


def test_a_store_that_counts_blindly_is_an_option():
    class Blind:
        async def add(self, *args, **kwargs):
            pass
    assert refused(Books, totals=Blind()) == ("counts_blindly", "store")
    Books(totals=Blind(), unidentified_writes=True)


async def test_two_companies_can_use_one_id():
    """The platform absorbs a call of each, and both turns are called the same."""
    books = Books(platform_stages={"shadow"}, platform_tenant="platform")
    for company in (US, THEM, US):
        await books.meter.record_turn(company, turn(call(), call(stage="shadow")), usage_id="run-1")
    assert [len(await books.rows(c)) for c in (US, THEM, "platform")] == [1, 1, 2]
    assert ((await books.total())[0], (await books.total(THEM))[0]) == (1_000_000, 1_000_000)


async def test_a_row_lost_twice_is_one_missing_row():
    books = Books(events=Fine(RULES))
    for _ in range(2):
        with pytest.raises(LedgerWriteError):
            await books.meter.record_turn(US, turn(), usage_id="run-1")
    books.fine.__class__ = InMemoryUsageEventStore
    await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert await books.meter.daily_spend_brl(tenant_id=US) == 4.0


@pytest.mark.parametrize("seed", range(20))
async def test_a_ledger_with_a_bad_connection_ends_with_what_was_used(seed):
    rnd = random.Random(seed)
    books = Books(clock=lambda: NOW)
    for store, write in ((books.totals, "add_once"), (books.fine, "record_many")):
        real = getattr(store, write)

        async def flaky(*args, _real=real):
            if rnd.random() < 0.3:
                raise ConnectionError("before")
            await _real(*args)
            if rnd.random() < 0.3:
                raise ConnectionError("after")
        setattr(store, write, flaky)
    used = {f"run-{n}": rnd.randrange(1, 900) for n in range(30)}
    owed = [name for name in used for _ in range(rnd.randrange(1, 4))]
    rnd.shuffle(owed)
    while owed:
        name = owed.pop(0)
        try:
            await books.meter.record_turn(US, turn(call(tokens_in=used[name])), usage_id=name)
        except LedgerWriteError as err:
            assert err.repeatable
            owed.append(name)
    assert (await books.total())[0] == sum(used.values())
    assert sorted(e.total_tokens for e in await books.rows()) == sorted(used.values())
    assert await books.meter.daily_tokens(tenant_id=US) == sum(used.values())


async def test_a_message_reported_again_is_one_message():
    books = Books()
    for usage_id in ("m1", "m1", "m2", "", ""):
        assert await record_outbound(books.meter.record_events, tenant_id=US, stage="reminder",
                                     text="hi", usage_id=usage_id) is True
    assert len(await books.rows()) == 4                                    # each unnamed one is its own


async def served(meter, *, ceiling, turns=100):
    """How much is spent by turns that each ask the day's ceiling first, as the gate does."""
    spent = 0.0
    for _ in range(turns):
        today = await meter.daily_spend_brl(tenant_id=US)
        if today is None or today >= ceiling:
            break
        spent += 2.5
        try:
            await meter.record_turn(US, turn(call(tokens_in=500_000)), identity_id="rosa")
        except (LedgerWriteError, ConnectionError):    # the turn was answered already
            pass
    return spent


@pytest.mark.parametrize("raw", [False, True], ids=["told", "raw"])
async def test_a_ceiling_never_reads_a_row_that_was_not_written_as_zero(raw):
    """A ceiling of 10.00 a day, turns of 2.50, and a fine ledger that takes no row."""
    options = dict(fx=Rate(5.0), clock=lambda: NOW, raw_store_errors=raw)
    assert await served(Books(**options).meter, ceiling=10.0) == 10.0       # the ledger works
    down = Books(events=Fine(RULES), **options)
    assert await down.fine.daily_spend_brl(tenant_id=US) == 0.0
    assert await served(down.meter, ceiling=10.0) == 2.5
    assert await down.meter.daily_tokens(tenant_id=US) is None
    assert await down.meter.daily_spend_brl(tenant_id=THEM) == 0.0         # nobody else is stopped


async def through_the_day(meter, now, *, ceiling):
    """A turn of 2.50 is asked for every minute of a day: what was spent, and for how many of those
    minutes nobody was served."""
    spent, refused_ = 0.0, 0
    for _ in range(24 * 60):
        served_ = await served(meter, ceiling=ceiling, turns=1)
        spent, refused_, now[0] = spent + served_, refused_ + (not served_), now[0] + 60.0
    return spent, refused_


async def test_one_lost_row_does_not_stop_a_company_for_a_day():
    """The ledger drops one row and works again: 1,439 minutes without service, for 2.50."""
    now = [NOW]
    books = Books(events=Fine(RULES), fx=Rate(5.0), clock=lambda: now[0])
    books.fine._clock = lambda: now[0]
    assert await served(books.meter, ceiling=1_000.0, turns=1) == 2.5
    books.fine.__class__ = InMemoryUsageEventStore
    assert await books.meter.daily_spend_brl(tenant_id=US) is None
    now[0] += 299.0
    assert await books.meter.daily_spend_brl(tenant_id=US) is None
    now[0] += 1.0
    assert await books.meter.daily_spend_brl(tenant_id=US) == 2.5          # the store alone says 0
    assert await books.meter.daily_tokens(tenant_id=US, identity_id="rosa") == 500_000
    assert await books.meter.daily_spend_brl(tenant_id=US, identity_id="hugo") == 0.0
    assert await served(books.meter, ceiling=10.0) == 7.5                  # what is left of the ceiling


async def test_a_ledger_that_takes_no_row_all_day_does_not_move_the_ceiling():
    now = [NOW]
    down = Books(events=Fine(RULES), fx=Rate(5.0), clock=lambda: now[0])
    assert await through_the_day(down.meter, now, ceiling=10.0) == (10.0, 24 * 60 - 4)
    assert await down.fine.daily_spend_brl(tenant_id=US) == 0.0
    now = [NOW]
    careful = Books(events=Fine(RULES), fx=Rate(5.0), clock=lambda: now[0], unknown_for_s=86_400.0)
    assert (await through_the_day(careful.meter, now, ceiling=10.0))[0] == 2.5


async def test_a_row_written_after_all_is_counted_high_and_never_low():
    now = [NOW]
    books = Books(clock=lambda: now[0], unknown_for_s=0.0)
    loses_the_answer(books.fine, "record_many")
    with pytest.raises(LedgerWriteError):
        await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert await books.meter.daily_spend_brl(tenant_id=US) == 8.0
    await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert await books.meter.daily_spend_brl(tenant_id=US) == 4.0


@pytest.mark.parametrize("answer, day", [(Decimal("1.5"), 5.5), (1, 5.0), (None, None), (True, True),
                                         ("7", "7")], ids=["decimal", "whole", "none", "bool", "text"])
async def test_a_store_that_answers_no_number_is_not_repaired(answer, day):
    class Odd(Fine):
        async def daily_spend_brl(self, **who):
            return answer
    meter = Books(events=Odd(RULES), clock=lambda: NOW, unknown_for_s=0.0).meter
    assert await meter.daily_spend_brl(tenant_id=US) is answer
    with pytest.raises(LedgerWriteError):
        await meter.record_turn(US, turn())
    assert await meter.daily_spend_brl(tenant_id=US) == day


async def test_taken_as_given_a_lost_row_with_no_amount_leaves_the_day_unknown():
    books = Books(rules=AS_GIVEN, events=Fine(AS_GIVEN), clock=lambda: NOW, unknown_for_s=0.0)
    with pytest.raises(LedgerWriteError):
        await books.meter.record_unbilled_events([row(fx_usd_brl=math.nan)], tenant_id=US)
    assert await books.meter.daily_spend_brl(tenant_id=US) is None
    assert await books.meter.daily_tokens(tenant_id=US) == 1_000_000


async def test_a_day_is_known_again_when_the_row_is_written_or_the_day_is_over():
    now = [NOW]
    books = Books(events=Fine(RULES), clock=lambda: now[0], unknown_for_s=86_400.0)

    async def lose(*rows, **more):
        with pytest.raises(LedgerWriteError) as caught:
            await books.meter.record_events(rows, tenant_id=US, **more)
        return caught.value.rows

    async def known(**who):
        return [await read(tenant_id=US, **who) is not None
                for read in (books.meter.daily_spend_brl, books.meter.daily_tokens)]
    lost = await lose(row(identity_id="rosa"), row(identity_id="rosa"))
    assert (await known(), await known(identity_id="rosa")) == ([False] * 2, [False] * 2)
    assert await known(identity_id="hugo") == [True] * 2                   # not his
    books.fine.__class__ = InMemoryUsageEventStore
    await books.meter.record_unbilled_events(lost[:1], tenant_id=US)
    assert await known() == [False] * 2                                    # there were two alike
    await books.meter.record_unbilled_events(lost[1:], tenant_id=US)
    assert await books.meter.daily_spend_brl(tenant_id=US) == 8.0
    books.fine.__class__ = Fine
    await lose(row())
    now[0] += 86_399.0
    assert await known() == [False] * 2
    now[0] += 1.5
    assert await known() == [True] * 2


async def test_a_missing_row_that_no_ceiling_counts_leaves_the_day_known():
    rules = LedgerRules(unstamped_rate=4.0, stages=StageRules(maintenance={"upkeep"}),
                        free_modalities={"none"})
    books = Books(rules=rules, events=Fine(rules))
    for free in (row(stage="upkeep"), row(modality="message", tokens_in=0, total_tokens=0)):
        with pytest.raises(LedgerWriteError):
            await books.meter.record_events([free], tenant_id=US)
        assert await books.meter.daily_spend_brl(tenant_id=US) == 0.0
    with pytest.raises(LedgerWriteError):
        await books.meter.record_events([row(modality="none")], tenant_id=US)
    assert await books.meter.daily_spend_brl(tenant_id=US) == 0.0          # it cost nothing
    assert await books.meter.daily_tokens(tenant_id=US) is None            # and it used tokens


async def test_every_way_a_write_can_be_lost_leaves_the_day_unknown():
    cancelled = Fine(RULES)
    cancelled.error = asyncio.CancelledError()
    for books, error in ((Books(events=cancelled), asyncio.CancelledError),
                         (Books(totals=Totals(1)), LedgerWriteError)):
        with pytest.raises(error):
            await books.meter.record_turn(US, turn(), usage_id="run-1")
        assert await books.meter.daily_spend_brl(tenant_id=US) is None
    # Made again, the call is written, and then the day is known.
    await books.meter.record_turn(US, turn(), usage_id="run-1")
    assert await books.meter.daily_spend_brl(tenant_id=US) == 4.0


async def test_a_write_that_fails_while_the_day_is_read_is_not_missed():
    class Slow(Fine):
        async def daily_spend_brl(self, **who):
            found = await super().daily_spend_brl(**who)
            with pytest.raises(LedgerWriteError):
                await meter.record_turn(US, turn())
            return found
    meter = Books(events=Slow(RULES)).meter
    assert await meter.daily_spend_brl(tenant_id=US) is None


async def test_a_row_written_while_the_day_is_read_is_not_missed():
    class Slow(InMemoryUsageEventStore):
        async def daily_spend_brl(self, **who):
            found = await super().daily_spend_brl(**who)
            await meter.record_turn(US, turn(), usage_id="run-1")
            return found
    fine = Fine(RULES)
    meter = Books(events=fine, unknown_for_s=0.0).meter
    with pytest.raises(LedgerWriteError):
        await meter.record_turn(US, turn(), usage_id="run-1")
    fine.__class__ = Slow
    assert await meter.daily_spend_brl(tenant_id=US) == 4.0


async def test_the_day_of_a_meter_that_keeps_no_rows_is_not_known():
    for rules in (RULES, AS_GIVEN):
        meter = Books(fine=False, rules=rules).meter
        await meter.record_turn(US, turn())
        assert await meter.daily_spend_brl(tenant_id=US) is None
        assert await meter.daily_tokens(tenant_id=US) is None
        assert await arefused(meter.daily_spend_brl(tenant_id="")) == ("company_missing", "tenant_id")


async def test_a_turn_that_spent_nothing_writes_no_rows():
    books = Books(events=Fine(RULES))                                      # it would refuse any
    usage = await books.meter.record_turn(US, SimpleNamespace(stage_metrics=[]))
    assert (usage.billable_tokens, usage.stage_rows, await books.total()) == (0, [], (0, 0.0, 0.0))


async def test_rows_are_not_missing_from_a_ledger_that_keeps_none():
    books = Books(fine=False, totals=Totals(1))
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_events([row()], tenant_id=US)
    assert caught.value.rows_missing == 0


async def test_an_unbilled_write_that_fails_raises_too():
    books = Books(events=Fine(RULES))
    with pytest.raises(LedgerWriteError) as caught:
        await books.meter.record_unbilled_events([row()], tenant_id=US)
    assert (caught.value.failed, caught.value.nothing_written) == ("rows", True)


async def test_a_cancelled_write_stays_cancelled_and_is_told(caplog):
    fine = Fine(RULES)
    fine.error = asyncio.CancelledError()
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await Books(events=fine).meter.record_turn(US, turn())
    assert "event=ledger_write_interrupted failed=rows totals_written=1 rows_missing=1" in caplog.text


async def test_the_stores_own_error_comes_out_only_when_asked_for():
    with pytest.raises(OSError, match="hunter2"):
        await Books(totals=Totals(1), raw_store_errors=True).meter.record_turn(US, turn())


# ── what a component holds ────────────────────────────────────────────────────────────────
def test_a_component_holds_a_meter_and_never_a_bare_store():
    meter = Books().meter
    assert isinstance(meter, UsageRecorder)
    assert require_recorder(meter, component="Voice") is meter
    with pytest.raises(TypeError, match="Voice needs a UsageRecorder .* got InMemoryUsageEventStore"):
        require_recorder(InMemoryUsageEventStore(RULES), component="Voice")


def test_running_unmetered_is_a_decision():
    with pytest.raises(TypeError, match="Voice needs a UsageRecorder and got None"):
        require_recorder(None, component="Voice")
    assert require_recorder(None, component="Voice", allow_unmetered=True) is None
    with pytest.raises(LedgerRefused):
        require_recorder(None, component="Voice", allow_unmetered="yes")
    with pytest.raises(TypeError):
        require_recorder(object(), component="Voice", allow_unmetered=True)


@pytest.mark.parametrize("name", [n for n in ledger.__all__ if is_dataclass(getattr(ledger, n))])
def test_what_the_ledger_answers_cannot_be_edited(name):
    """Three can: a row is stamped as it is written, and two are added up in place."""
    frozen = getattr(ledger, name).__dataclass_params__.frozen
    assert frozen is (name not in {"UsageEvent", "StageUsage", "TurnUsage"})


# ── a message that left without a turn ────────────────────────────────────────────────────
async def test_a_message_is_a_row_with_no_cost_and_no_text():
    books = Books()
    assert await record_outbound(books.meter.record_events, tenant_id=US, stage="reminder",
                                 text="the oven is on", identity_id="rosa") is True
    (kept,) = await books.rows()
    assert (kept.stage, kept.modality, kept.identity_id, kept.total_tokens, kept.chars,
            kept.provider_cost_usd) == ("reminder", "message", "rosa", 0, 14, 0.0)
    assert kept.created_at > 0 and "oven" not in repr(kept)


async def test_a_message_that_was_not_counted_says_so(caplog):
    send = dict(tenant_id=US, stage="reminder", text="hi")
    assert await record_outbound(None, **send) is False
    assert not caplog.records                                              # nothing failed
    assert await record_outbound(Books(fine=False).meter.record_events, **send) is False
    assert await record_outbound(Books(events=Fine(RULES)).meter.record_events, **send) is False
    assert await record_outbound(Books().meter.record_events, **{**send, "tenant_id": ""}) is False
    assert await record_outbound(Books().meter.record_events, **{**send, "text": 5}) is False
    assert "event=outbound_usage_record_failed stage=reminder error=LedgerWriteError" in caplog.text
    assert "hunter2" not in caplog.text and US not in caplog.text


@pytest.mark.parametrize("stage", ["two\nlines", "x" * 65, "a b", None, 7],
                         ids=["newline", "long", "space", "none", "number"])
async def test_a_stage_that_is_no_label_is_not_logged(stage, caplog):
    await record_outbound(explode, tenant_id=US, stage=stage, text="hi")
    assert "event=outbound_usage_record_failed stage=- error=RuntimeError" in caplog.text


async def test_a_recorder_that_says_nothing_is_believed():
    given = []

    async def quiet(events, *, tenant_id):
        given.extend(events)
    assert await record_outbound(quiet, tenant_id=US, stage="reminder", text="hi") is True
    # Whose it is, is asked before the recorder: this one would have taken anybody's.
    assert await record_outbound(quiet, tenant_id="", stage="reminder", text="hi") is False
    assert await record_outbound(quiet, tenant_id=US, stage="reminder", text=None,
                                 identity_id=None) is True
    assert [(e.tokens_in, e.tokens_out, e.total_tokens, e.provider_cost_usd, e.chars,
             e.identity_id) for e in given] == [(0, 0, 0, 0.0, 2, ""), (0, 0, 0, 0.0, 0, "")]


# ── the allowance ─────────────────────────────────────────────────────────────────────────
def limited(limit, **options):
    plan = None if limit is None else Plan("small", limit, 1.0)
    return Books(plan_for=lambda scope: plan, hard_limit=True, **options)


async def test_without_a_hard_limit_overage_is_charged_and_not_blocked():
    books = Books(plan_for=lambda scope: Plan("small", 1, 1.0))
    await books.meter.record_turn(US, turn())
    assert await books.meter.allow(US) is True


async def test_a_hard_limit_closes_at_the_allowance():
    books = limited(1_000_001)
    assert await books.meter.allow(US) is True
    await books.meter.record_turn(US, turn())
    assert await books.meter.allow(US) is True                             # one token left
    await books.meter.record_events([row(tokens_in=1, total_tokens=1)], tenant_id=US)
    assert await books.meter.allow(US) is False
    assert await books.meter.allow(THEM) is True
    assert await limited(1).meter.allow(US) is True                        # one token is a grant


@pytest.mark.parametrize("price", [0.0, 0.5, 3.0])
@pytest.mark.parametrize("used", [0, 1, 50_000_000])
@pytest.mark.parametrize("limit", [0, 0.0])
async def test_an_allowance_of_zero_is_no_quota_here_and_in_the_pure_decision(limit, used, price):
    """Whatever was used and at any price, :func:`evaluate_budget` reads a stated 0 as no monthly quota."""
    books = Books(plan_for=lambda scope: Plan("open", limit, price), hard_limit=True)
    await books.meter.record_events([row(tokens_in=used, total_tokens=used)], tenant_id=US)
    assert not evaluate_budget(BudgetInputs(monthly_token_limit=limit, monthly_tokens_used=used,
                                            overage_price=price)).blocked
    assert await books.meter.allow(US) is True


async def test_an_allowance_nobody_stated_is_not_zero():
    unstated = Books(plan_for=lambda scope: Plan("half", None, 1.0), hard_limit=True)
    assert await unstated.meter.allow(US) is False


@pytest.mark.parametrize("limit", [None, -5, math.inf], ids=["no-plan", "minus", "inf"])
async def test_a_plan_that_says_no_limit_in_no_known_way_is_not_an_open_door(limit):
    assert await limited(limit).meter.allow(US) is False
    assert await limited(limit, no_allowance_is_unlimited=True).meter.allow(US) is True


@pytest.mark.parametrize("limit", [math.nan, True, "many"], ids=["nan", "true", "text"])
async def test_a_plan_that_cannot_be_read_is_never_an_open_door(limit):
    for option in (False, True):
        assert await limited(limit, no_allowance_is_unlimited=option).meter.allow(US) is False


async def test_an_allowance_is_asked_for_by_a_company():
    assert await arefused(limited(5).meter.allow("")) == ("company_missing", "scope")


# ── the bill ──────────────────────────────────────────────────────────────────────────────
async def test_the_bill_is_of_the_period_asked_for(caplog):
    books = Books()
    await books.meter.record_events([row(), row(period="2031-04", tokens_in=3_000_000,
                                                total_tokens=3_000_000)], tenant_id=US)
    plan = Plan("small", 1_000_000, overage_price=2.0, base_price=10.0)
    closed = await books.meter.bill(US, plan, period="2031-04")
    assert (closed.total_tokens, closed.overage_tokens, closed.total) == (3_000_000, 2_000_000, 14.0)
    assert closed.provider_cost_usd == 3.0
    assert (await books.meter.bill(US, plan)).total == 10.0
    assert not caplog.records


@pytest.mark.parametrize("won, lost", [("UPDATE 1", "UPDATE 0"), (1, 0), ("t", "f"), (True, False)],
                         ids=["command-tag", "row-count", "text", "literal"])
async def test_four_workers_do_not_charge_one_period_four_times(won, lost, caplog):
    """An overage of 32.00, and a store that says in its own words which of the four won."""
    class Adapter(InMemoryUsageStore):
        async def claim_overage_billing(self, scope, period):
            return won if await super().claim_overage_billing(scope, period) else lost
    totals = Adapter()
    workers = [Books(totals=totals).meter for _ in range(4)]
    charged = [32.0 for meter in workers if await meter.claim_overage(US, MONTH)]
    assert sum(charged) == (32.0 if won is True else 0.0)
    assert ("event=overage_claim_unsupported store=Adapter" in caplog.text) is (won is not True)


async def test_a_period_is_claimed_through_the_store():
    books = Books()
    assert await books.meter.claim_overage(US, MONTH) is True
    assert await books.meter.claim_overage(US, MONTH) is False
    await books.meter.release_overage(US, MONTH)
    assert await books.meter.claim_overage(US, MONTH) is True


class Lax:
    """A store that answers for anybody, and for no month."""

    async def _yes(self, *_args, **_kwargs):
        return True

    add_once = total = claim_overage_billing = release_overage_billing = by_stage = origin_tokens = _yes


async def test_the_meter_asks_whose_even_when_the_store_does_not():
    lax = Books(totals=Lax(), events=Lax(), plan_for=lambda scope: Plan("p", 5, 1.0), hard_limit=True)
    meter = lax.meter
    for ask in (meter.claim_overage, meter.release_overage):
        assert await arefused(ask("", MONTH)) == ("company_missing", "scope")
        assert await arefused(ask(US, "")) == ("period_missing", "period")
        await ask(US, MONTH)
    idle = SimpleNamespace(stage_metrics=[])
    assert await arefused(meter.record_turn("", idle)) == ("company_missing", "tenant_id")
    assert await arefused(meter.allow("")) == ("company_missing", "scope")
    assert await arefused(meter.bill(None, Plan("p", 5, 1.0))) == ("company_missing", "scope")
    for read in (meter.usage_by_stage, meter.origin_tokens):
        assert await arefused(read(" ")) == ("company_missing", "tenant_id")
        assert await arefused(read(US, period="")) == ("period_missing", "period")
        assert await read(US) is True
    given = Books(rules=AS_GIVEN, totals=Lax(), events=Lax()).meter
    assert await given.claim_overage("", "") is True


async def test_a_store_that_cannot_promise_once_is_never_charged_from(caplog):
    class Old:
        async def total(self, scope, period):
            return 5

    books = Books(totals=Old(), unidentified_writes=True)
    assert await books.meter.claim_overage(US, MONTH) is False
    await books.meter.release_overage(US, MONTH)
    assert (await books.meter.bill(US, Plan("p", 1, 0.0))).provider_cost_usd == 0.0
    assert "event=overage_claim_unsupported store=Old" in caplog.text
    assert "event=ledger_provider_cost_unread store=Old" in caplog.text


# ── reading through the meter ─────────────────────────────────────────────────────────────
async def test_nothing_to_read_is_not_nothing_used():
    books, blind = Books(), Books(fine=False)
    assert await books.meter.origin_tokens(US) == {}
    assert await blind.meter.origin_tokens(US) is None
    assert await blind.meter.usage_by_stage(US) == []
    await books.meter.record_events([row(key_origin="tenant"), row(period="2031-04")], tenant_id=US)
    assert await books.meter.origin_tokens(US, period=MONTH) == {"tenant": 1_000_000}
    assert await books.meter.origin_tokens(US, since=NOW + 1) == {}
    assert [u.count for u in await books.meter.usage_by_stage(US, period=MONTH)] == [1]
    assert [u.count for u in await books.meter.usage_by_stage(US)] == [2]

    class Older:
        pass
    assert await Books(events=Older()).meter.origin_tokens(US) is None
