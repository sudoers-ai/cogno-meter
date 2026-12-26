"""
cogno_meter.ledger.meter — who is charged for a call, and what is written down.

:class:`Meter` is the one door into the ledger. It prices each call once, stamps the day's exchange
rate, and writes to both shapes of it: the TOTALS (allowance and bill) and the FINE rows (reports
and the daily ceiling). A component that spends holds the meter, never a store: a store writes one
half, and the other half is the invoice.

Three things it promises about money:

* usage is written for the company that was PASSED, and a row that names another one is refused
  before anything is written;
* the totals advance by exactly what the fine rows carry;
* usage is counted once, however often it is reported: each row has a
  :attr:`~cogno_meter.ledger.events.UsageEvent.usage_id`, and neither ledger takes one twice;
* a write that failed raises (:class:`~cogno_meter.ledger.errors.LedgerWriteError`), says which of
  the two ledgers already holds the usage, and hands back the rows that were not written;
* a daily ceiling that asks the METER never takes such a row for zero: for ``unknown_for_s`` the
  answer is ``None``, which is "not measured", and for the rest of the day what the row cost is added.
  Only the process that lost the row knows of it.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from dataclasses import astuple, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from typing import (Any, Callable, Collection, Iterable, Optional, Protocol, Sequence, TypeVar,
                    runtime_checkable)

from cogno_meter.billing import compute_bill
from cogno_meter.ledger.breakdown import StageUsage
from cogno_meter.ledger.checks import (
    MAX_INSTANT,
    MAX_RATE,
    check_company,
    check_number,
    check_period,
    check_positive,
    check_switch,
    check_usage_id,
    names,
)
from cogno_meter.ledger.errors import LedgerRefused, LedgerWriteError
from cogno_meter.ledger.events import (
    MESSAGE_MODALITY,
    PAID_CALL_MODALITY,
    MeteredTurn,
    UsageEvent,
    absorbed_by_platform,
    brl,
    check_event,
    price_event,
    rows_of_calls,
)
from cogno_meter.ledger.periods import current_period
from cogno_meter.ledger.rules import LedgerRules
from cogno_meter.ledger.skills import turn_skill_key
from cogno_meter.ledger.stores import DAY_S, UsageEntry, UsageEventStore, UsageStore
from cogno_meter.pricing import PriceBook
from cogno_meter.types import Bill, Plan

logger = logging.getLogger("cogno_meter.ledger.meter")

_T = TypeVar("_T")
_LABEL = re.compile(r"[A-Za-z0-9_.:\-]{1,64}\Z")


@runtime_checkable
class UsageRecorder(Protocol):
    """What a component that spends has to hold. A bare :class:`UsageEventStore` is NOT one."""

    async def record_events(self, events: "Sequence[UsageEvent]", *, tenant_id: str) -> Any: ...


def require_recorder(recorder: Optional[Any], *, component: str,
                     allow_unmetered: bool = False) -> Optional[Any]:
    """Check an injected recorder when the component is BUILT.

    Early, because the paths that record swallow their errors (counting must not break the work
    being counted): a wrong one would only show up as a short invoice at the end of the month.
    ``None`` is refused for the same reason. ``allow_unmetered=True`` accepts it — unsafe: whatever
    the component spends is then in no ledger, no ceiling and no bill."""
    check_switch(allow_unmetered, "allow_unmetered")
    if recorder is None and not allow_unmetered:
        raise TypeError(
            f"{component} needs a UsageRecorder and got None: what it spends would be recorded "
            f"nowhere. Pass allow_unmetered=True if that is the decision.")
    if recorder is None or isinstance(recorder, UsageRecorder):
        return recorder
    raise TypeError(
        f"{component} needs a UsageRecorder (e.g. cogno_meter.ledger.Meter), got "
        f"{type(recorder).__name__}. A bare UsageEventStore writes only the fine rows: the "
        f"allowance and the overage would not see this usage.")


@dataclass(frozen=True)
class TurnFacts:
    """What the caller knows about a turn that its metrics do not say. Labels: none of it changes
    an amount."""

    #: Who executed it. "" = not recorded.
    persona_id: str = ""
    #: A hand-over inside the turn (:attr:`UsageEvent.is_lean`).
    is_lean: bool = False
    #: The tools it used. An empty list means it used NONE; ``None`` means nobody knows, and the
    #: rows then carry no skill key.
    tools: "Optional[Sequence[str]]" = None
    #: ``model -> "tenant" | "platform" | None``: whose credential that model was charged to.
    #: ``None`` for a model that cannot be told apart — not measured, never a guess.
    key_origin: "Optional[Callable[[str], Optional[str]]]" = None


class ExtraEvents(Protocol):
    """Rows of a turn that no stage's metrics carry, because a TOOL spent them.

    Called once per turn. Each row is for the company and the period given. A row of
    ``PAID_CALL_MODALITY`` brings its own price; any other is priced by the book."""

    def __call__(self, ctx: Any, *, tenant_id: str, period: str, identity_id: str,
                 session_id: str) -> "Sequence[UsageEvent]": ...


@dataclass(frozen=True)
class LedgerWrite:
    """What a call to the meter wrote, now or the first time it was made."""

    #: The ``(company, period)`` totals the call's usage is in. A call repeated after its month ended
    #: names the new one, and its usage stays in the old.
    totals: "tuple[tuple[str, str], ...]" = ()
    #: Fine rows held. 0 with no fine ledger.
    rows: int = 0


@dataclass
class TurnUsage:
    """What one turn cost the company it was recorded for."""

    billable_tokens: int
    provider_cost_usd: float
    #: The fine rows written, one list per entry of ``ctx.stage_metrics``. Empty with no fine
    #: ledger. Take a stage's cost from here; pricing it again is a second answer.
    stage_rows: list = field(default_factory=list)
    #: The rows that belong to no stage (:class:`ExtraEvents`). Empty with no fine ledger.
    tool_rows: list = field(default_factory=list)
    #: What the calls the platform pays for cost. NOT part of the two amounts above.
    platform_cost_usd: float = 0.0


@dataclass
class _Total:
    tokens: int = 0
    usd: float = 0.0
    brl: float = 0.0
    entries: "list[UsageEntry]" = field(default_factory=list)


class _Unwritten:
    """The fine rows of the last day that a store did not take, by this process's own account, and when
    each was lost."""

    def __init__(self, clock: "Callable[[], float]", unknown_for_s: float) -> None:
        self._clock = clock
        self._unknown_for_s = unknown_for_s
        self._rows: "dict[tuple, list[tuple[float, UsageEvent]]]" = {}

    @staticmethod
    def _usage(row: UsageEvent) -> tuple:
        """The row's id. Without one: what was spent, by whom and on what, and not when it was written
        nor the rate of that day."""
        if row.usage_id:
            return row.tenant_id, row.usage_id
        return astuple(replace(row, created_at=0.0, fx_usd_brl=0.0))

    def keep(self, rows: "Sequence[UsageEvent]") -> "tuple[UsageEvent, ...]":
        now = self._clock()
        kept = tuple(replace(e, created_at=e.created_at or now) for e in rows)
        self._forget(now - DAY_S)
        for e in kept:
            same = self._rows.setdefault(self._usage(e), [])
            if e.usage_id:                       # the same row, lost once more
                same.clear()
            same.append((now, e))
        return kept

    def written(self, rows: "Sequence[UsageEvent]") -> None:
        for e in rows if self._rows else ():
            usage = self._usage(e)
            same = self._rows.get(usage)
            if same:
                same.pop()
                if not same:
                    del self._rows[usage]

    def cost(self, counts: "Callable[[UsageEvent], bool]",
             amount: "Callable[[UsageEvent], float]") -> "Optional[float]":
        """What the missing rows add up to. ``None`` is not known: one of them was lost less than
        ``unknown_for_s`` ago, or has no amount."""
        now = self._clock()
        self._forget(now - DAY_S)
        missing = [(at, e) for same in self._rows.values() for at, e in same if counts(e)]
        if any(now - at < self._unknown_for_s for at, _ in missing):
            return None
        try:
            return sum(amount(e) for _, e in missing)
        except LedgerRefused:                    # taken by an unchecked ledger, and no number
            return None

    def _forget(self, before: float) -> None:
        if self._rows:
            held = {usage: [(at, e) for at, e in same if e.created_at >= before]
                    for usage, same in self._rows.items()}
            self._rows = {usage: same for usage, same in held.items() if same}


class Meter:
    """Records usage, and computes the bill from what was recorded.

    Everything that decides an amount is required: the price book, the name the embedder is priced
    under, and the two rates — ``rules.unstamped_rate``, for a row that carries none, and
    ``fallback_rate``, for a total with no row to stamp. ``fx`` answers the day's rate
    (``async today()``); its rate is stamped on every row. ``events=None`` keeps no fine rows, and
    is written out by whoever decides it.

    ``platform_stages`` names the calls whose cost the PLATFORM absorbs: they stay out of the
    company's totals, and their fine rows are filed under ``platform_tenant``.

    A daily ceiling reads :meth:`daily_spend_brl` and :meth:`daily_tokens` HERE and not in the store,
    which cannot know of a row it did not take. ``clock`` (epoch seconds) says what a day is.
    ``unknown_for_s`` is how long after a row was lost the day is answered ``None``, and the company
    refused: five minutes for the store to come back and the row to be written. After that the row is
    counted from memory. ``0`` counts it at once; a day (``86_400``) refuses for the whole of it.

    ``unidentified_writes=True`` takes usage that has no ``usage_id``, and adds to the totals through
    :meth:`UsageStore.add`, which keeps no ids. Unsafe: usage reported twice, by a retry after a lost
    answer or by a message delivered again, is charged twice.

    ``raw_store_errors=True`` lets a store's own exception through instead of a
    :class:`LedgerWriteError`. Unsafe: its text may carry an address or a credential, and nothing
    says which ledger holds the usage."""

    def __init__(
        self,
        store: UsageStore,
        *,
        events: Optional[UsageEventStore],
        rules: LedgerRules,
        book: PriceBook,
        embedding_model: str,
        fallback_rate: float,
        fx: Optional[Any] = None,
        period_fn: "Callable[[], str]" = current_period,
        platform_stages: "Collection[str]" = frozenset(),
        platform_tenant: str = "",
        extra_events: "Sequence[ExtraEvents]" = (),
        facts_of: "Optional[Callable[[Any], TurnFacts]]" = None,
        skill_of: "Callable[[str], str]" = str,
        plan_for: "Optional[Callable[[str], Optional[Plan]]]" = None,
        hard_limit: bool = False,
        no_allowance_is_unlimited: bool = False,
        raw_store_errors: bool = False,
        unidentified_writes: bool = False,
        clock: "Callable[[], float]" = time.time,
        unknown_for_s: float = 300.0,
    ) -> None:
        check_positive(fallback_rate, "fallback_rate", most=MAX_RATE)
        check_number(unknown_for_s, "unknown_for_s", most=DAY_S)
        for value, name in ((hard_limit, "hard_limit"), (raw_store_errors, "raw_store_errors"),
                            (no_allowance_is_unlimited, "no_allowance_is_unlimited"),
                            (unidentified_writes, "unidentified_writes")):
            check_switch(value, name)
        if not unidentified_writes and not callable(getattr(store, "add_once", None)):
            raise LedgerRefused("counts_blindly", "store")
        if not isinstance(embedding_model, str) or not embedding_model.strip():
            raise LedgerRefused("model_missing", "embedding_model")
        if hard_limit and plan_for is None:
            raise LedgerRefused("no_plan", "plan_for")
        self._platform_stages = names(platform_stages, "platform_stages")
        if self._platform_stages:
            check_company(platform_tenant, "platform_tenant")
        self._platform_tenant = platform_tenant
        self._store = store
        self._events = events
        self._rules = rules
        self._book = book
        self._embedding_model = embedding_model
        self._fallback_rate = fallback_rate
        self._fx = fx
        self._period_fn = period_fn
        self._extra_events = tuple(extra_events)
        self._facts_of = facts_of
        self._skill_of = skill_of
        self._plan_for = plan_for
        self._hard_limit = hard_limit
        self._no_allowance_is_unlimited = no_allowance_is_unlimited
        self._raw_store_errors = raw_store_errors
        self._identified = not unidentified_writes
        self._checked = rules.unchecked is not True
        self._unwritten = _Unwritten(clock, unknown_for_s)

    # ── the allowance ─────────────────────────────────────────────────────────────────────
    async def allow(self, scope: str) -> bool:
        """Whether ``scope`` may run another turn. Always, without ``hard_limit``: overage is
        charged and not blocked.

        An allowance of ``0`` is no monthly quota, as in :func:`cogno_meter.evaluate_budget`, and
        never stops a turn. One that is absent, negative or infinite was not stated: the company is
        NOT allowed. ``no_allowance_is_unlimited=True`` reads a company with no plan, and a negative
        or infinite allowance, as "no limit" — unsafe: a plan that failed to load then runs for free
        without end."""
        if not self._hard_limit or self._plan_for is None:
            return True
        self._named(scope, "scope")
        plan = self._plan_for(scope)
        if plan is None:
            return self._no_allowance_is_unlimited
        limit = plan.monthly_token_limit
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            return False
        if limit == 0:
            return True
        if limit < 0 or limit == math.inf:
            return self._no_allowance_is_unlimited
        return await self._store.total(scope, self._period_fn()) < limit

    # ── writing ───────────────────────────────────────────────────────────────────────────
    async def record_turn(self, tenant_id: str, ctx: MeteredTurn, *, usage_id: str = "",
                          identity_id: str = "", session_id: str = "", started_at: float = 0.0,
                          turn_failed: bool = False) -> TurnUsage:
        """Record one finished turn for ``tenant_id``.

        ``usage_id`` names this EXECUTION of the turn, and is required: recorded again under it, the
        turn is not counted again. Make it when the turn runs. The id of the message will not do where a
        message can be executed twice: the second run spends too, and is refused under the first's id.

        ``started_at`` (epoch seconds) is when the turn STARTED, and every row carries it: a turn's
        rows then share one instant, and a turn that changes something about the customer is filed
        before that change and not after it. 0 leaves it to the store.

        ``turn_failed`` labels the rows of a turn that died half-way. It changes no amount: what
        was spent was spent."""
        if self._checked:
            check_company(tenant_id)
            check_number(started_at or 0.0, "started_at", most=MAX_INSTANT)
        if self._identified:
            check_usage_id(usage_id)
        period = self._period_fn()
        if self._checked:
            check_period(period)
        facts = self._facts(ctx)
        calls = list(ctx.stage_metrics)
        by_platform = [(m.stage or "") in self._platform_stages for m in calls]
        by_stage = rows_of_calls(
            calls, tenant_id=tenant_id, period=period, book=self._book, rules=self._rules,
            embedding_model=self._embedding_model, identity_id=identity_id, session_id=session_id,
            is_lean=bool(facts.is_lean))
        extra = [self._extra(produce, ctx, tenant_id=tenant_id, period=period,
                             identity_id=identity_id, session_id=session_id)
                 for produce in self._extra_events]

        # What the company is charged: its own calls and what its tools spent. The amounts are the
        # rows' own, so the totals and the rows cannot disagree.
        own = [e for rows, platform in zip(by_stage, by_platform) if not platform for e in rows]
        charged = own + [e for rows in extra for e in rows]
        billable = sum(e.total_tokens for e in charged)
        # Added in this order, and not in the rows': the last bit of a sum of fractions depends on
        # it, and what is priced by the token has always been added before what is priced by the call.
        provider_usd = sum(e.provider_cost_usd for e in charged if not _per_call(e))
        for rows in extra:
            provider_usd += sum(e.provider_cost_usd for e in rows if _per_call(e))
        platform_usd = sum(e.provider_cost_usd for rows, platform in zip(by_stage, by_platform)
                           if platform for e in rows)

        # Filed in place: `by_stage` stays aligned with the turn's metrics.
        for rows, platform in zip(by_stage, by_platform):
            if platform:
                absorbed_by_platform(rows, platform_tenant=self._platform_tenant)
        events = [e for rows in by_stage for e in rows] + [e for rows in extra for e in rows]
        self._label(events, facts, started_at=started_at, turn_failed=turn_failed)
        if usage_id:
            # The company is in it, with its length: the platform's rows come from several.
            for n, e in enumerate(events):
                e.usage_id = e.usage_id or f"{len(tenant_id)}:{tenant_id}:{usage_id}:{n}"
        if self._checked:
            for e in events:
                check_event(e)
        if self._events is None:
            events = []
        if events:
            # Stamped first: the total in BRL is the sum of what the company's own rows carry.
            await self._stamp_rate(events)
            in_brl = [brl(e, self._rules) for e in charged]
            provider_brl = sum(in_brl)
        else:
            rate = await self._todays_rate() or self._fallback_rate
            in_brl = [e.provider_cost_usd * rate for e in charged]
            provider_brl = provider_usd * rate
        total = _Total(billable, provider_usd, provider_brl, [
            UsageEntry(e.usage_id, e.total_tokens, e.provider_cost_usd, cost)
            for e, cost in zip(charged, in_brl)])
        await self._write([((tenant_id, period), total)], events)
        kept = self._events is not None
        return TurnUsage(billable_tokens=billable, provider_cost_usd=provider_usd,
                         stage_rows=by_stage if kept else [],
                         tool_rows=[e for rows in extra for e in rows] if kept else [],
                         platform_cost_usd=platform_usd)

    async def record_events(self, events: "Iterable[UsageEvent]", *,
                            tenant_id: str) -> LedgerWrite:
        """Record usage spent OUTSIDE a turn, for ``tenant_id``, in both ledgers.

        The rows are priced here: whoever spends builds the row, names it (``usage_id``), and the
        meter puts the money on it. A row that names another company, or has no id, refuses the whole
        call, and nothing is written."""
        rows = list(events)
        self._only(rows, tenant_id)
        return await self._record(rows)

    async def record_mixed_events(self, events: "Iterable[UsageEvent]") -> LedgerWrite:
        """:meth:`record_events` for rows of SEVERAL companies, each written to the one it names.

        Unsafe wherever the rows are meant to be one company's: nothing here can tell a row that
        names the wrong one, and that company is the one that pays."""
        return await self._record(list(events))

    async def record_unbilled_events(self, events: "Iterable[UsageEvent]", *,
                                     tenant_id: str) -> LedgerWrite:
        """Record usage in the FINE rows only: priced, counted, and charged to nobody's allowance.

        For what the platform absorbs (:func:`absorbed_by_platform`, with ``tenant_id`` the
        platform's own). With no fine ledger there is nowhere to write it, and the answer says 0
        rows."""
        rows = list(events)
        self._only(rows, tenant_id)
        if not rows or self._events is None:
            return LedgerWrite()
        self._price(rows)
        await self._stamp_rate(rows)
        return await self._write([], rows)

    async def _record(self, rows: "list[UsageEvent]") -> LedgerWrite:
        if not rows:
            return LedgerWrite()
        self._price(rows)
        await self._stamp_rate(rows)
        totals: "dict[tuple[str, str], _Total]" = {}
        for e in rows:
            acc = totals.setdefault((e.tenant_id, e.period or self._period_fn()), _Total())
            acc.tokens += e.total_tokens
            acc.usd += e.provider_cost_usd
            cost = brl(e, self._rules)
            acc.brl += cost
            acc.entries.append(UsageEntry(e.usage_id, e.total_tokens, e.provider_cost_usd, cost))
        return await self._write(list(totals.items()), rows)

    def _only(self, rows: "Sequence[UsageEvent]", tenant_id: str) -> None:
        """Every row is ``tenant_id``'s. Not something ``unchecked`` turns off."""
        check_company(tenant_id)
        if any(e.tenant_id != tenant_id for e in rows):
            raise LedgerRefused("other_company", "tenant_id")

    def _price(self, rows: "Sequence[UsageEvent]", *, named: bool = True) -> None:
        """Check every row, price every row, and only then touch any."""
        if self._identified and named:
            for e in rows:
                check_usage_id(e.usage_id)
        if self._checked:
            for e in rows:
                check_event(e)
        for e, cost in zip(rows, [price_event(e, self._book, self._rules) for e in rows]):
            e.provider_cost_usd = cost

    def _extra(self, produce: ExtraEvents, ctx: Any, *, tenant_id: str, period: str,
               identity_id: str, session_id: str) -> "list[UsageEvent]":
        rows = list(produce(ctx, tenant_id=tenant_id, period=period, identity_id=identity_id,
                            session_id=session_id))
        if any(e.tenant_id != tenant_id for e in rows):
            raise LedgerRefused("other_company", "tenant_id")
        if any(e.period != period for e in rows):
            raise LedgerRefused("other_period", "period")
        self._price(rows, named=False)           # the turn names the ones that came without an id
        return rows

    async def _write(self, totals: "Sequence[tuple[tuple[str, str], _Total]]",
                     rows: "Sequence[UsageEvent]") -> LedgerWrite:
        """The totals, then the fine rows. Two stores and no transaction across them, so whoever is
        told it failed is told what had already been written."""
        fine = self._events
        if fine is None:
            rows = []
        done: "list[tuple[str, str]]" = []
        for (scope, period), t in totals:
            write = partial(self._store.add_once, scope, period, tuple(t.entries)) if (
                self._identified) else partial(
                self._store.add, scope, period, billable_tokens=int(t.tokens),
                provider_cost_usd=float(t.usd), provider_cost_brl=float(t.brl))
            await self._attempt("totals", done, rows, write)
            done.append((scope, period))
        if rows and fine is not None:
            await self._attempt("rows", done, rows, partial(fine.record_many, rows))
            self._unwritten.written(rows)
        return LedgerWrite(totals=tuple(done), rows=len(rows))

    async def _attempt(self, what: str, done: "Sequence[tuple[str, str]]",
                       rows: "Sequence[UsageEvent]", write: "Callable[[], Any]") -> None:
        try:
            await write()
            return
        except asyncio.CancelledError:
            self._unwritten.keep(rows)
            logger.warning("event=ledger_write_interrupted failed=%s totals_written=%d "
                           "rows_missing=%d", what, len(done), len(rows))
            raise
        except Exception as exc:                       # noqa: BLE001 — re-raised below, by class
            lost = self._unwritten.keep(rows)
            if self._raw_store_errors:
                raise
            error_class = type(exc).__name__
            repeatable = self._identified and not isinstance(exc, LedgerRefused)
        logger.warning("event=ledger_write_failed failed=%s totals_written=%d rows_missing=%d "
                       "error=%s", what, len(done), len(rows), error_class)
        # Out of the handler, so the store's exception is not chained to this one.
        raise LedgerWriteError(failed=what, totals_written=tuple(done), rows=lost,
                               error_class=error_class, repeatable=repeatable)

    # ── labels: they never cost a row ─────────────────────────────────────────────────────
    def _facts(self, ctx: Any) -> TurnFacts:
        read = self._facts_of
        if read is None:
            return TurnFacts()

        def asked() -> TurnFacts:
            facts = read(ctx)
            if not isinstance(facts, TurnFacts):
                raise TypeError("facts_of answers a TurnFacts")
            return facts
        return _label_or(TurnFacts(), asked)

    def _label(self, events: "Sequence[UsageEvent]", facts: TurnFacts, *, started_at: float,
               turn_failed: bool) -> None:
        persona_id = str(facts.persona_id or "")
        tools, origin_of = facts.tools, facts.key_origin
        skills = "" if tools is None else _label_or(
            "", lambda: turn_skill_key(tools, skill_of=self._skill_of))
        origins: "dict[str, Optional[str]]" = {} if origin_of is None else {
            model: _label_or(None, partial(origin_of, model)) for model in {e.model for e in events}}
        for e in events:
            if started_at:
                e.created_at = float(started_at)
            if turn_failed:
                e.turn_failed = True
            if persona_id:
                e.persona_id = persona_id
            if origins.get(e.model) is not None:
                e.key_origin = origins[e.model]
            if skills:
                e.skills = skills

    # ── the rate ──────────────────────────────────────────────────────────────────────────
    async def _todays_rate(self) -> "Optional[float]":
        """The day's rate, or ``None``. A rate that cannot be had, or is no rate, never costs a
        record: the usage is written and converts at the rate named for that case."""
        if self._fx is None:
            return None
        try:
            rate = await self._fx.today()
            if rate and not self._checked and not isinstance(rate, bool):
                rate = float(rate)
        except Exception as exc:                       # noqa: BLE001
            if not self._checked:
                raise
            logger.warning("event=ledger_rate_unavailable error=%s", type(exc).__name__)
            return None
        if not rate:
            return None
        if isinstance(rate, Decimal):
            rate = float(rate)
        try:
            check_positive(rate, "fx", most=MAX_RATE if self._checked else math.inf)
        except LedgerRefused as refused:
            logger.warning("event=ledger_rate_refused reason=%s", refused.code)
            return None
        return float(rate)

    async def _stamp_rate(self, events: "Sequence[UsageEvent]") -> None:
        rate = await self._todays_rate()
        if rate:
            for e in events:
                e.fx_usd_brl = rate

    # ── reading ───────────────────────────────────────────────────────────────────────────
    def _named(self, company: str, field: str, period: Optional[str] = None) -> None:
        """Whose, and of which month: asked here too, so a store that does not ask is no gap."""
        if self._checked:
            check_company(company, field)
            if period is not None:
                check_period(period)

    async def usage_by_stage(self, tenant_id: str, *,
                             period: Optional[str] = None) -> "list[StageUsage]":
        """Usage by stage and model. Empty with no fine ledger."""
        self._named(tenant_id, "tenant_id", period)
        if self._events is None:
            return []
        return await self._events.by_stage(tenant_id, period=period)

    async def daily_spend_brl(self, *, tenant_id: str,
                              identity_id: Optional[str] = None) -> "Optional[float]":
        """What the last day cost (:meth:`UsageEventStore.daily_spend_brl`), with the rows this process
        could not write; or ``None`` when that is not known: there is no fine ledger, or a row that
        would count was lost less than ``unknown_for_s`` ago.

        ``None`` is not zero, and a ceiling has to refuse on it: with a store that takes no rows, zero
        is what an endless spend reads as. Writing the row again (:attr:`LedgerWriteError.rows`) makes
        the day known at once. A row the store had taken after all, with its answer lost, is counted
        twice until then: too high, and never too low.

        A row is only known to be missing by the process that failed to write it, and until it stops.
        Another one reads the store, where that row is zero: with several processes the ceiling is each
        one's own, unless they share the rows that were lost (``docs/HOST_INTEGRATION.md``)."""
        return await self._of_the_day("daily_spend_brl", "provider_cost_usd", tenant_id, identity_id)

    async def daily_tokens(self, *, tenant_id: str,
                           identity_id: Optional[str] = None) -> "Optional[int]":
        """:meth:`daily_spend_brl` in tokens."""
        return await self._of_the_day("daily_tokens", "total_tokens", tenant_id, identity_id)

    async def _of_the_day(self, read: str, column: str, tenant_id: str,
                          identity_id: Optional[str]) -> Any:
        check_company(tenant_id)

        def counts(e: UsageEvent) -> bool:
            return (e.tenant_id == tenant_id and identity_id in (None, e.identity_id)
                    and getattr(e, column) > 0 and e.stage not in self._rules.stages.maintenance)

        def amount(e: UsageEvent) -> float:
            return e.total_tokens if column == "total_tokens" else brl(e, self._rules)
        before = None if self._events is None else self._unwritten.cost(counts, amount)
        if before is None:
            return None
        found = await getattr(self._events, read)(tenant_id=tenant_id, identity_id=identity_id)
        # Asked again: while the store was being read a write may have failed, or a missing row may
        # have been written too late to be in the answer.
        after = self._unwritten.cost(counts, amount)
        if after is None:
            return None
        missing = max(before, after)
        if not missing or isinstance(found, bool) or not isinstance(found, (int, float, Decimal)):
            return found                         # what is no number stays none, for the ceiling to refuse
        return (float(found) if isinstance(found, Decimal) else found) + missing

    async def origin_tokens(self, tenant_id: str, *, period: Optional[str] = None,
                            since: Optional[float] = None) -> "Optional[dict[Optional[str], int]]":
        """Tokens by whose credential was charged (:meth:`UsageEventStore.origin_tokens`).

        ``None`` = there is nothing to read it from, which is not "none were used" (``{}``): a
        discount computed from the first would be a guess."""
        self._named(tenant_id, "tenant_id", period)
        read = getattr(self._events, "origin_tokens", None) if self._events is not None else None
        if read is None:
            return None
        return await read(tenant_id, period=period, since=since)

    # ── the bill ──────────────────────────────────────────────────────────────────────────
    async def claim_overage(self, scope: str, period: str) -> bool:
        """Take the right to charge ``period`` once (:meth:`UsageStore.claim_overage_billing`).

        Only the literal ``True`` from the store is a claim won. Anything else is ``False``: a driver's
        ``"UPDATE 0"`` is a true value in Python, and so is the ``"UPDATE 1"`` of the one that won. A
        store that has no claim to take cannot promise ONCE either: better unbilled than billed twice."""
        self._named(scope, "scope", period)
        claim = getattr(self._store, "claim_overage_billing", None)
        won = None if claim is None else await claim(scope, period)
        if not isinstance(won, bool):
            logger.warning("event=overage_claim_unsupported store=%s", type(self._store).__name__)
        return won is True

    async def release_overage(self, scope: str, period: str) -> None:
        """Give the claim back after a charge that failed."""
        self._named(scope, "scope", period)
        release = getattr(self._store, "release_overage_billing", None)
        if release is not None:
            await release(scope, period)

    async def bill(self, scope: str, plan: Plan, *, period: str = "") -> Bill:
        """The bill of ``period`` (the current one when it is left out) from the totals."""
        self._named(scope, "scope")
        period = period or self._period_fn()
        billable = await self._store.total(scope, period)
        read_cost = getattr(self._store, "provider_cost_usd", None)
        if read_cost is None:
            logger.warning("event=ledger_provider_cost_unread store=%s",
                           type(self._store).__name__)
        provider_usd = await read_cost(scope, period) if read_cost is not None else 0.0
        return compute_bill(plan=plan, billable_tokens=billable, provider_cost_usd=provider_usd,
                            book=self._book)


def _per_call(event: UsageEvent) -> bool:
    return str(event.modality or "").lower() == PAID_CALL_MODALITY


def _label_or(missing: _T, read: "Callable[[], _T]") -> _T:
    """A label, or ``missing`` when it cannot be read: a label never costs the row it was for."""
    try:
        return read()
    except Exception as exc:                           # noqa: BLE001
        logger.warning("event=ledger_labels_unread error=%s", type(exc).__name__)
        return missing


#: What :func:`record_outbound` is given: a bound :meth:`Meter.record_events`, and nothing that
#: could ask how much credit is left.
RecordUsage = Callable[..., Any]


async def record_outbound(record: "Optional[RecordUsage]", *, tenant_id: str, stage: str,
                          text: str, identity_id: str = "", usage_id: str = "") -> bool:
    """Count ONE message that left without a turn (a reminder, an alert). Zero cost, still a row.

    Counting is not gating. This runs AFTER the message is gone, so it never blocks and never
    raises; and it is handed a bound method and not a meter, so a path that must keep a promise
    has no way to ask whether there is credit for it.

    ``usage_id`` names this one sending, for a caller that may report it again. Left out, every call is
    a message of its own.

    Returns whether a row was WRITTEN. ``False`` means it went out and was not counted."""
    if record is None:
        return False
    now = datetime.now(timezone.utc)
    try:
        check_company(tenant_id)
        written = await record([UsageEvent(
            tenant_id=tenant_id, period=current_period(now=now), stage=stage, model="",
            modality=MESSAGE_MODALITY, tokens_in=0, tokens_out=0, total_tokens=0,
            provider_cost_usd=0.0, identity_id=identity_id or "", chars=len(text or ""),
            created_at=now.timestamp(), usage_id=usage_id or uuid.uuid4().hex)], tenant_id=tenant_id)
    except Exception as exc:                           # noqa: BLE001 — the message already left
        logger.warning("event=outbound_usage_record_failed stage=%s error=%s",
                       stage if isinstance(stage, str) and _LABEL.match(stage) else "-",
                       type(exc).__name__)
        return False
    return written.rows > 0 if isinstance(written, LedgerWrite) else True
