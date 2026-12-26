"""
cogno_meter.ledger.stores — the two shapes the ledger is kept in, and an in-memory copy of each.

* :class:`UsageStore` — the TOTALS: one row per ``(company, period)``. Small, and what the
  allowance and the bill read.
* :class:`UsageEventStore` — the FINE rows: one per call. What reports and the daily ceiling read.

The durable adapters are the caller's. The in-memory ones are for development and tests, and they
are also the reference: an adapter that answers differently for the same rows is wrong.

Every read of the fine rows names a company. A sum across every company is a different question and
has its own argument.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import (TYPE_CHECKING, Callable, Collection, Iterable, Iterator, Optional, Protocol,
                    Sequence, Tuple, TypeVar, runtime_checkable)

from cogno_meter.ledger.breakdown import (
    GROUP_GRANULARITIES,
    IdentitySpend,
    SpendBreakdown,
    StageSpend,
    StageUsage,
    breakdown_events,
    check_granularity,
    rooms_of,
)
from cogno_meter.ledger.checks import (
    MAX_TOTAL,
    MAX_TOTAL_AMOUNT,
    check_company,
    check_count,
    check_identity,
    check_instant,
    check_number,
    check_period,
    check_positive,
    check_summable,
    check_switch,
    check_usage_id,
    names,
)
from cogno_meter.ledger.errors import LedgerRefused
from cogno_meter.ledger.events import UsageEvent, brl, check_event, check_summed
from cogno_meter.ledger.rules import LedgerRules

if TYPE_CHECKING:
    from cogno_meter.ledger.skills import SkillCostBreakdown

_T = TypeVar("_T")
#: ``(company, usage id)``, and what was counted under it: tokens, and the cost at the provider.
_Name = Tuple[str, str]
_Amount = Tuple[int, float]

#: A rolling day, in seconds.
DAY_S = 86_400.0
#: The longest window that can be asked for, in seconds: a century.
_MAX_WINDOW_S = 3_155_760_000.0


def maintenance_exclusion_sql(maintenance: "Collection[str]") -> "tuple[str, list]":
    """The ONE fragment (and its parameters) that takes the maintenance stages out of a sum.

    For every query that has to agree about what the daily ceiling counts: two copies of a filter
    are how a part comes back larger than its whole. ``COALESCE`` because a comparison with NULL is
    NULL, which would DROP the row from the sum. Sorted, so the parameter does not depend on the
    order of a set."""
    return " AND COALESCE(stage, '') <> ALL(%s)", [sorted(names(maintenance, "maintenance"))]


def like_prefix_pattern(prefix: str, *, blank_matches_everything: bool = False) -> str:
    """The ONE ``LIKE`` pattern for a literal prefix: ``\\``, ``%`` and ``_`` match themselves.

    One left unescaped widens a money query to a whole company, and so does a blank prefix, whose
    pattern is ``%``: it is refused. ``blank_matches_everything=True`` returns that pattern —
    unsafe wherever the prefix is what keeps one person's rows from another's."""
    check_switch(blank_matches_everything, "blank_matches_everything")
    if not prefix and not blank_matches_everything:
        raise LedgerRefused("prefix_missing", "prefix")
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def aware(moment: Optional[datetime], field: str = "onboarded_at") -> Optional[datetime]:
    """``moment``, which must carry a time zone. A naive one would be compared in the server's zone
    by one store and in the process's by another: two answers about one person."""
    if moment is not None and moment.tzinfo is None:
        raise LedgerRefused("naive_time", field)
    return moment


@dataclass(frozen=True)
class UsageEntry:
    """What one piece of usage adds to a period's total."""

    usage_id: str
    billable_tokens: int
    provider_cost_usd: float
    provider_cost_brl: float = 0.0


@runtime_checkable
class UsageStore(Protocol):
    """The totals, by billing ``scope`` (the company) and ``period``.

    Each method RAISES when it could not do what it was asked: a write that returns normally is
    counted as written. To be billed from, a store also answers ``provider_cost_usd(scope,
    period)``, as :class:`InMemoryUsageStore` does."""

    async def add_once(self, scope: str, period: str, entries: "Sequence[UsageEntry]") -> None:
        """Add every entry whose ``usage_id`` this ``scope`` has not counted, in ANY period, and skip
        the others: a call is repeated when its answer was lost, and that can be after midnight.

        One transaction with the record of the ids, all of it or none: an id kept without its amount is
        usage nobody pays for, and an amount without its id is one that can be charged twice. An id that
        comes back with another amount is refused, never skipped: two pieces of work share it."""
        ...

    async def add(self, scope: str, period: str, *, billable_tokens: int,
                  provider_cost_usd: float, provider_cost_brl: float = 0.0) -> None:
        """Add, whoever is asking and however often. Only a meter that takes usage with no id
        (``unidentified_writes``) writes through it."""
        ...

    async def total(self, scope: str, period: str) -> int: ...

    async def claim_overage_billing(self, scope: str, period: str) -> bool:
        """Take the right to bill this period: ``True`` to the ONE caller that wins, ever.

        A single conditional write inside the store. A read followed by a write would let two
        workers both find it free and both charge. A store may answer ``False`` for a period it
        has no row for: there is nothing to bill."""
        ...

    async def release_overage_billing(self, scope: str, period: str) -> None:
        """Give the claim back after a charge that FAILED. Never after one that went through: the
        marker is the record that the period was billed."""
        ...


@dataclass
class _Total:
    billable_tokens: int = 0
    provider_cost_usd: float = 0.0
    provider_cost_brl: float = 0.0
    overage_billed: bool = False


def _first_time(items: "Iterable[tuple[_T, Optional[_Name], _Amount]]",
                held: "dict[_Name, _Amount]") -> "tuple[list[_T], dict[_Name, _Amount]]":
    """The items no ledger holds, and what their ids name. An item with no name is always new."""
    fresh: "list[_T]" = []
    named: "dict[_Name, _Amount]" = {}
    for item, name, amount in items:
        if name is not None:
            before = held.get(name, named.get(name))
            if before is not None:
                if before != amount:
                    raise LedgerRefused("usage_id_reused", "usage_id")
                continue
            named[name] = amount
        fresh.append(item)
    return fresh, named


class InMemoryUsageStore:
    """A dict-backed :class:`UsageStore`.

    ``unchecked=True`` takes any company, period and size of amount — see :class:`LedgerRules`."""

    def __init__(self, *, unchecked: bool = False) -> None:
        check_switch(unchecked, "unchecked")
        self._by_key: "dict[tuple[str, str], _Total]" = {}
        self._counted: "dict[_Name, _Amount]" = {}
        self._unchecked = unchecked

    async def add_once(self, scope: str, period: str, entries: "Sequence[UsageEntry]") -> None:
        key = self._key(scope, period)
        for e in entries:
            check_usage_id(e.usage_id)
            self._amounts(e.billable_tokens, e.provider_cost_usd, e.provider_cost_brl)
        fresh, named = _first_time(
            [(e, (scope, e.usage_id), (e.billable_tokens, e.provider_cost_usd)) for e in entries],
            self._counted)
        advance = (sum(e.billable_tokens for e in fresh), sum(e.provider_cost_usd for e in fresh),
                   sum(e.provider_cost_brl for e in fresh))
        self._amounts(*advance)
        self._counted.update(named)
        self._advance(key, *advance)

    async def add(self, scope: str, period: str, *, billable_tokens: int,
                  provider_cost_usd: float, provider_cost_brl: float = 0.0) -> None:
        key = self._key(scope, period)
        self._amounts(billable_tokens, provider_cost_usd, provider_cost_brl)
        self._advance(key, billable_tokens, provider_cost_usd, provider_cost_brl)

    def _amounts(self, billable_tokens: int, provider_cost_usd: float,
                 provider_cost_brl: float) -> None:
        if not self._unchecked:
            check_count(billable_tokens, "billable_tokens", most=MAX_TOTAL)
            check_number(provider_cost_usd, "provider_cost_usd", most=MAX_TOTAL_AMOUNT)
            check_number(provider_cost_brl, "provider_cost_brl", most=MAX_TOTAL_AMOUNT)
        for value, field in ((billable_tokens, "billable_tokens"),
                             (provider_cost_usd, "provider_cost_usd"),
                             (provider_cost_brl, "provider_cost_brl")):
            check_summable(value, field)

    def _advance(self, key: "tuple[str, str]", billable_tokens: int, provider_cost_usd: float,
                 provider_cost_brl: float) -> None:
        led = self._by_key.setdefault(key, _Total())
        led.billable_tokens += billable_tokens
        led.provider_cost_usd += provider_cost_usd
        led.provider_cost_brl += provider_cost_brl

    def _key(self, scope: str, period: str) -> "tuple[str, str]":
        if not self._unchecked:
            check_company(scope, "scope")
            check_period(period)
        return scope, period

    async def total(self, scope: str, period: str) -> int:
        led = self._by_key.get(self._key(scope, period))
        return led.billable_tokens if led else 0

    async def provider_cost_usd(self, scope: str, period: str) -> float:
        led = self._by_key.get(self._key(scope, period))
        return led.provider_cost_usd if led else 0.0

    async def provider_cost_brl(self, scope: str, period: str) -> float:
        led = self._by_key.get(self._key(scope, period))
        return led.provider_cost_brl if led else 0.0

    async def claim_overage_billing(self, scope: str, period: str) -> bool:
        led = self._by_key.setdefault(self._key(scope, period), _Total())
        if led.overage_billed:
            return False
        led.overage_billed = True
        return True

    async def release_overage_billing(self, scope: str, period: str) -> None:
        led = self._by_key.get(self._key(scope, period))
        if led:
            led.overage_billed = False


@runtime_checkable
class UsageEventStore(Protocol):
    """The fine rows. ``period`` and ``since`` (epoch seconds, inclusive) narrow a read; left out,
    it covers everything the company has."""

    async def record_many(self, events: "Sequence[UsageEvent]") -> None:
        """Write every row, or raise having written none.

        A row whose ``(tenant_id, usage_id)`` is already held is SKIPPED: a unique index, and an insert
        that does nothing on conflict. One that comes back with another amount is refused. A row with
        no id is written every time."""
        ...

    async def by_stage(self, tenant_id: str, *, period: Optional[str] = None,
                       since: Optional[float] = None) -> "list[StageUsage]": ...

    async def cost_brl_by_key_origin(self, tenant_id: str, *, period: Optional[str] = None,
                                     since: Optional[float] = None) -> dict:
        """Cost by whose credential was charged: ``tenant``, ``platform`` and ``unknown``, each
        added up on its own. Anything that is not exactly one of the first two is ``unknown``."""
        ...

    async def origin_tokens(self, tenant_id: str, *, period: Optional[str] = None,
                            since: Optional[float] = None) -> "dict[Optional[str], int]":
        """Tokens by the RAW value of ``key_origin``, ``None`` included."""
        ...

    async def skill_cost(self, tenant_id: str, *, period: Optional[str] = None,
                         since: Optional[float] = None) -> "SkillCostBreakdown":
        """Cost by skill (:func:`cogno_meter.ledger.skills.skill_cost_breakdown`) over the same
        rows as :meth:`by_stage`, so the two add up to the same total."""
        ...

    async def tenant_spend(self, tenant_id: str, *, period: Optional[str] = None) -> float: ...

    async def top_identities(self, tenant_id: str, *, period: Optional[str] = None,
                             since: Optional[float] = None, limit: int) -> "list[dict]": ...

    async def daily_spend_brl(self, *, tenant_id: str, identity_id: Optional[str] = None,
                              window_s: float = DAY_S) -> float:
        """What the last ``window_s`` seconds cost — the DAILY CEILING's number.

        :attr:`StageRules.maintenance` is left out, so this is not the bill: the bill is the
        totals."""
        ...

    async def daily_tokens(self, *, tenant_id: str, identity_id: Optional[str] = None,
                           window_s: float = DAY_S) -> int:
        """:meth:`daily_spend_brl` in tokens: the same rows. It bounds what a model that costs
        nothing to run would never bring to a ceiling in money."""
        ...

    async def synthetic_spend_brl(self, *, tenant_id: str, prefix: str,
                                  window_s: float = DAY_S) -> float:
        """The part of :meth:`daily_spend_brl` spent by identities whose id starts with
        ``prefix``. A blank prefix is nobody."""
        ...

    async def conversation_spend_brl(
            self, *, tenant_id: str, identity_ids: "Sequence[str]",
            room_prefixes: "Sequence[str]", period: Optional[str] = None
    ) -> "tuple[dict[str, float], dict[str, float]]":
        """``(by_identity, by_room)``: one sum per one-to-one conversation and one per room,
        maintenance left out. A person's rows inside a room belong to the room's line only. A
        conversation with no rows is ``0.0``, never missing."""
        ...

    async def identity_spend_summary(self, tenant_id: str, identity_id: str, *,
                                     onboarded_at: Optional[datetime]) -> IdentitySpend:
        """One person's spend, split at ``onboarded_at`` (aware; ``None`` = no such instant)."""
        ...

    async def spend_breakdown(self, tenant_id: str, *, granularity: str, since: float,
                              until: float, limit: int, tz_name: str = "UTC",
                              identity_id: Optional[str] = None,
                              room_prefix: Optional[str] = None,
                              by_model: bool = False) -> SpendBreakdown:
        """The window ``[since, until)`` cut by ``granularity``. Nothing is left out of it.

        ``identity_id`` narrows it to one person and ``room_prefix`` to one room."""
        ...


class InMemoryUsageEventStore:
    """A list-backed :class:`UsageEventStore`, and the reference for a durable one.

    It keeps its own copy of each row: changing an event after it was recorded does not change the
    ledger. With ``rules.unchecked`` it holds the event it was given, and changing one does."""

    def __init__(self, rules: LedgerRules, *, clock: "Callable[[], float]" = time.time) -> None:
        self._events: "list[UsageEvent]" = []
        self._held: "dict[_Name, _Amount]" = {}
        self._rules = rules
        self._clock = clock
        self._checked = rules.unchecked is not True

    async def record_many(self, events: "Sequence[UsageEvent]") -> None:
        rows = list(events)
        now = self._clock()
        for e in rows:
            (check_event if self._checked else check_summed)(e)
        rows, named = _first_time(
            [(e, (e.tenant_id, e.usage_id) if e.usage_id else None,
              (e.total_tokens, e.provider_cost_usd)) for e in rows], self._held)
        self._held.update(named)
        for e in rows:
            if not e.created_at:
                e.created_at = now
        self._events.extend([replace(e) for e in rows] if self._checked else rows)

    # ── one definition of "the rows of this company, in this period, since then" ──────────
    def _rows(self, tenant_id: str, period: Optional[str] = None,
              since: Optional[float] = None) -> "Iterator[UsageEvent]":
        if self._checked:
            check_company(tenant_id)
            if period is not None:
                check_period(period)
            if since is not None:
                check_instant(since, "since")
        return self._summable(
                e for e in self._events
                if e.tenant_id == tenant_id and (period is None or e.period == period)
                and (since is None or not (e.created_at or 0) < since))

    def _window(self, tenant_id: Optional[str], identity_id: Optional[str], window_s: float,
                across_companies: bool = False) -> "Iterator[UsageEvent]":
        """The rows the daily ceiling counts: the last ``window_s`` seconds, no maintenance.

        Every company is added up when that is asked for by name, and never because the company came
        out empty: an unchecked ledger refuses that one too."""
        if self._checked:
            check_switch(across_companies, "across_companies")
        if not (across_companies is True and tenant_id is None):
            check_company(tenant_id)
        if self._checked:
            check_identity(identity_id)
            check_positive(window_s, "window_s", most=_MAX_WINDOW_S)
        cutoff = self._clock() - window_s
        return self._summable(
                e for e in self._events
                if e.created_at >= cutoff and e.stage not in self._rules.stages.maintenance
                and (tenant_id is None or e.tenant_id == tenant_id)
                and (identity_id is None or e.identity_id == identity_id))

    def _summable(self, rows: "Iterator[UsageEvent]") -> "Iterator[UsageEvent]":
        """``rows``, asked again on the way out where the ledger holds the events themselves: one of
        them can have been changed since it was recorded."""
        for e in rows:
            if not self._checked:
                check_summed(e)
            yield e

    # ── reads ─────────────────────────────────────────────────────────────────────────────
    async def by_stage(self, tenant_id: str, *, period: Optional[str] = None,
                       since: Optional[float] = None) -> "list[StageUsage]":
        agg: "dict[tuple[str, str, bool], StageUsage]" = {}
        for e in self._rows(tenant_id, period, since):
            is_lean = bool(e.is_lean)
            row = agg.setdefault((e.stage, e.model, is_lean),
                                 StageUsage(stage=e.stage, model=e.model, count=0, total_tokens=0,
                                            provider_cost_usd=0.0, is_lean=is_lean))
            row.count += 1
            row.total_tokens += e.total_tokens
            row.tokens_in += e.tokens_in
            row.tokens_out += e.tokens_out
            row.provider_cost_usd += e.provider_cost_usd
            row.provider_cost_brl += brl(e, self._rules)
        return sorted(agg.values(), key=lambda s: s.total_tokens, reverse=True)

    async def skill_cost(self, tenant_id: str, *, period: Optional[str] = None,
                         since: Optional[float] = None) -> "SkillCostBreakdown":
        from cogno_meter.ledger.skills import skill_cost_breakdown
        return skill_cost_breakdown(list(self._rows(tenant_id, period, since)),
                                    tenant_id=tenant_id, rules=self._rules, period=period,
                                    since=since)

    async def cost_brl_by_key_origin(self, tenant_id: str, *, period: Optional[str] = None,
                                     since: Optional[float] = None) -> dict:
        out = {"tenant": 0.0, "platform": 0.0, "unknown": 0.0}
        for e in self._rows(tenant_id, period, since):
            bucket = e.key_origin if e.key_origin in ("tenant", "platform") else "unknown"
            out[bucket or "unknown"] += brl(e, self._rules)
        return out

    async def origin_tokens(self, tenant_id: str, *, period: Optional[str] = None,
                            since: Optional[float] = None) -> "dict[Optional[str], int]":
        out: "dict[Optional[str], int]" = {}
        for e in self._rows(tenant_id, period, since):
            out[e.key_origin] = out.get(e.key_origin, 0) + int(e.total_tokens)
        return out

    async def tenant_spend(self, tenant_id: str, *, period: Optional[str] = None) -> float:
        return sum(e.provider_cost_usd for e in self._rows(tenant_id, period))

    async def top_identities(self, tenant_id: str, *, period: Optional[str] = None,
                             since: Optional[float] = None, limit: int) -> "list[dict]":
        """The largest spenders, costliest first."""
        if self._checked:
            check_count(limit, "limit")
        agg: "dict[str, dict]" = {}
        for e in self._rows(tenant_id, period, since):
            row = agg.setdefault(e.identity_id, {"identity_id": e.identity_id, "spend": 0.0,
                                                 "spend_brl": 0.0, "total_tokens": 0})
            row["spend"] += e.provider_cost_usd
            row["spend_brl"] += brl(e, self._rules)
            row["total_tokens"] += e.total_tokens
        return sorted(agg.values(), key=lambda r: r["spend"], reverse=True)[:limit]

    async def daily_spend_brl(self, *, tenant_id: Optional[str],
                              identity_id: Optional[str] = None, window_s: float = DAY_S,
                              across_companies: bool = False) -> float:
        """See :meth:`UsageEventStore.daily_spend_brl`. ``across_companies=True`` with
        ``tenant_id=None`` adds every company up: one person's id can exist in two of them."""
        return sum(brl(e, self._rules) for e in self._window(tenant_id, identity_id, window_s,
                                                             across_companies))

    async def daily_tokens(self, *, tenant_id: Optional[str], identity_id: Optional[str] = None,
                           window_s: float = DAY_S, across_companies: bool = False) -> int:
        """See :meth:`UsageEventStore.daily_tokens` and :meth:`daily_spend_brl`."""
        return sum(int(e.total_tokens) for e in self._window(tenant_id, identity_id, window_s,
                                                             across_companies))

    async def session_spend_brl(self, *, tenant_id: str, session_prefix: str,
                                window_s: float = DAY_S) -> float:
        """The part of :meth:`daily_spend_brl` spent in sessions whose id starts with
        ``session_prefix`` — a room's. A blank prefix is no session."""
        rows = self._window(tenant_id, None, window_s)
        if not session_prefix:
            return 0.0
        return sum(brl(e, self._rules) for e in rows
                   if str(e.session_id or "").startswith(session_prefix))

    async def synthetic_spend_brl(self, *, tenant_id: str, prefix: str,
                                  window_s: float = DAY_S) -> float:
        rows = self._window(tenant_id, None, window_s)
        return sum(brl(e, self._rules) for e in rows
                   if bool(prefix) and (e.identity_id or "").startswith(prefix))

    async def conversation_spend_brl(
            self, *, tenant_id: str, identity_ids: "Sequence[str]",
            room_prefixes: "Sequence[str]", period: Optional[str] = None
    ) -> "tuple[dict[str, float], dict[str, float]]":
        rooms = rooms_of(self._rules)
        rows = self._rows(tenant_id, period)
        if self._checked:
            for wanted in identity_ids:
                check_identity(wanted, "identity_ids")
        by_identity: "dict[str, float]" = {i: 0.0 for i in identity_ids}
        by_room: "dict[str, float]" = {p: 0.0 for p in room_prefixes}
        for e in rows:
            if e.stage in self._rules.stages.maintenance:
                continue
            sid = str(e.session_id or "")
            iid = e.identity_id or ""
            if iid in by_identity and not rooms.is_room_line(sid, tenant_id):
                by_identity[iid] += brl(e, self._rules)
            for p in by_room:
                if p and sid.startswith(p):
                    by_room[p] += brl(e, self._rules)
                    break
        return by_identity, by_room

    async def identity_spend_summary(self, tenant_id: str, identity_id: str, *,
                                     onboarded_at: Optional[datetime]) -> IdentitySpend:
        """A row stamped exactly AT the instant is maintenance."""
        boundary = aware(onboarded_at)
        if self._checked:
            check_identity(identity_id or "")
        rows = [e for e in self._rows(tenant_id) if e.identity_id == identity_id]
        cutoff = boundary.timestamp() if boundary is not None else None
        acq = rows if cutoff is None else [e for e in rows if e.created_at < cutoff]
        stages: "dict[str, list]" = {}
        for e in rows:
            row = stages.setdefault(e.stage, [0, 0.0])
            row[0] += e.total_tokens
            row[1] += brl(e, self._rules)
        by_stage = tuple(sorted((StageSpend(stage=k, tokens=int(v[0]), cost_brl=float(v[1]))
                                 for k, v in stages.items()),
                                key=lambda st: (-st.cost_brl, -st.tokens, st.stage)))
        # Added up from the rows after the instant, not "total less acquisition": a store that
        # filters both sides in SQL has to agree with this to the cent.
        maintenance_brl = 0.0 if cutoff is None else sum(
            brl(e, self._rules) for e in rows if e.created_at >= cutoff)
        stamps = [e.created_at for e in rows]
        days = {datetime.fromtimestamp(t, tz=timezone.utc).date() for t in stamps}
        return IdentitySpend(
            tenant_id=tenant_id, identity_id=identity_id,
            sessions=len({e.session_id for e in rows if e.session_id}),
            tokens_in=sum(e.tokens_in for e in rows), tokens_out=sum(e.tokens_out for e in rows),
            tokens=sum(e.total_tokens for e in rows),
            cost_brl=sum(brl(e, self._rules) for e in rows),
            acquisition_cost_brl=sum(brl(e, self._rules) for e in acq),
            acquisition_tokens=sum(e.total_tokens for e in acq),
            maintenance_cost_brl=maintenance_brl,
            acquisition_complete=cutoff is not None,
            first_at=datetime.fromtimestamp(min(stamps), tz=timezone.utc) if stamps else None,
            last_at=datetime.fromtimestamp(max(stamps), tz=timezone.utc) if stamps else None,
            by_stage=by_stage, active_days=tuple(sorted(days)))

    async def spend_breakdown(self, tenant_id: str, *, granularity: str, since: float,
                              until: float, limit: int, tz_name: str = "UTC",
                              identity_id: Optional[str] = None,
                              room_prefix: Optional[str] = None,
                              by_model: bool = False) -> SpendBreakdown:
        check_granularity(granularity)
        if self._checked:
            check_instant(since, "since")
            check_instant(until, "until")
            check_identity(identity_id)
            if room_prefix is not None and not room_prefix:
                raise LedgerRefused("prefix_missing", "room_prefix")
        rows = [e for e in self._rows(tenant_id)
                if since <= float(e.created_at or 0.0) < until
                and (identity_id is None or e.identity_id == identity_id)]
        if room_prefix:
            rows = [e for e in rows if str(e.session_id or "").startswith(room_prefix)]
        if granularity in GROUP_GRANULARITIES:
            rooms = rooms_of(self._rules)
            rows = [e for e in rows if rooms.is_room_line(str(e.session_id or ""), tenant_id)]
        return breakdown_events(rows, granularity, rules=self._rules, tz_name=tz_name, limit=limit,
                                by_model=by_model)
