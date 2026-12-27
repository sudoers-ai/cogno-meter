"""
cogno_meter.reports.costs — what a company spent on AI, and what each person did.

:class:`CostReports` reads a :class:`~cogno_meter.ledger.UsageEventStore` and answers in text, and in
figures for a chart. It holds no connection and writes no query: the company, the person and the window go
to the store as arguments, and the cut is one of a closed list before it gets there.

**Whose figures.** Every report names one company. The role check the caller hands in opens everybody's
figures or only the caller's own; anything it does not say clearly is a refusal. Who is asking is
``caller_id``, which the application fills from its own session. ``user_id`` and ``person`` are arguments a
model writes: they narrow a report, and never say who asked. ``None`` in both is the only way to ask for the
company as a whole: a blank one is refused.

Which rooms a company has is told to who sees everybody. A caller who sees only their own figures asks among
the rooms they used in that window, and every other name ends in one sentence, after the same reads.

**Which window.** The header of every figure names the stretch it was added up over. The reports about one
person that are not a cut add up their whole history, because that is what the ledger answers for one
person, and they say so beside the window that was asked for.

**What could not be read is not zero.** A store that fails, or answers something that is no amount, gives an
answer with the status :data:`~cogno_meter.reports.UNREAD` and no figures. So does a cut whose lines do not
make its total: a turn may be written in the middle of a read, so the cut is read once more, and one that is
still open then was not measured. The log carries the class of the error and never its text.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Protocol, Sequence, Union

from cogno_meter._numbers import usable_number
from cogno_meter.ledger.breakdown import (GROUP_GRANULARITIES, SPEND_GRANULARITIES, TIME_GRANULARITIES,
                                          IdentitySpend, SpendBreakdown, SpendGroup, StageUsage)
from cogno_meter.ledger.checks import check_switch
from cogno_meter.ledger.rules import LedgerRules
from cogno_meter.reports._text import echo, fold, one_line, text_of, whole
from cogno_meter.reports.access import Reach, ReachOf, read_reach
from cogno_meter.reports.answers import ReportAnswer, measured, refused, unread
from cogno_meter.reports.cuts import (DEFAULT_GRANULARITY, DEFAULT_MESSAGE_LINES, MAX_COST_LINES,
                                      MODEL_SPLIT_CUTS, SERIES_BY, LineNames, ReportLabels, adds_up,
                                      models_only, person_name, point_of, remainder, render, same_figures)
from cogno_meter.reports.figures import NUMBERS_EN, check_style, count, money, spent
from cogno_meter.reports.names import (ASK, LEFT_OUT, SURE, Found, NameSearchFailed, SearchName,
                                       find_by_name, same_name)
from cogno_meter.reports.windows import (COST_WINDOWS, MAX_WINDOW_DAYS, CostWindow, bucket_bounds,
                                         is_yet_to_come, period_cutoff, period_label, resolve_cost_window,
                                         resolve_explicit_window, whole_history_note,
                                         with_empty_buckets)

logger = logging.getLogger(__name__)

#: How many people the list of the largest spenders holds.
TOP_SPENDERS = 5
#: How many registered names a sentence lists.
MAX_LISTED_ROOMS = 10
#: How many names the question about a person offers.
MAX_OFFERED_PEOPLE = 3
#: How many rooms of their own a question is compared with, for who sees only their own figures. It is a
#: constant: a cap that followed the number of registered rooms would tell it.
MAX_OWN_ROOMS = 1000
#: The code inside the one sentence a failed read answers with.
COST_READ_FAILED = "cost_read_failed"
_DAY_S = 86_400.0

_ACCESS_DENIED = "Access denied: token cost analytics are restricted to staff."
_NO_COMPANY = "Tenant ID missing for token analytics."
# The caller may see only their own figures, and nobody said who they are. It is a refusal: the only other
# answer would be the whole company's.
_NO_IDENTITY = ("This turn carries no identified staff member, so there is nobody for these "
                "costs to be about. Say that the caller could not be identified — this is an "
                "access rule working as intended, not a failure.")
# The caller may see only their own figures and named somebody. It does not say whether that person exists.
_OWN_COSTS_ONLY = ("You can only see your own AI costs — another person's consumption is not "
                   "something this assistant discloses. Ask without naming anybody to see "
                   "your own.")
# An argument that was filled in with nothing says a person was meant and does not say who.
_BLANK_PERSON = ("Not available: the person asked about is blank. Give a name or a user_id, or leave both "
                 "out.")
# The summary and the breakdown by stage of somebody who sees everybody: no person narrows them.
_COMPANY_ONLY = ("Not available: that report is the whole company's. For one person, ask for the dimension "
                 "'user', or for a granularity.")
# The reports that are not a cut read no room, and the ledger's reads they are made of have no end.
_NOT_OF_A_GROUP = ("Not available: that report cannot be narrowed to one group. For one group, ask for a "
                   "granularity.")
_NOT_OF_THOSE_DAYS = ("Not available: that report cannot be narrowed to those days. For those days, ask for a "
                      "granularity.")
_NO_LEDGER = "Fine-grained token ledger (UsageEventStore) is not configured."
_NO_ROOMS = "Not available: groups are not readable here."
_ROOMS_UNREAD = "Not available: the registered groups could not be read."
# The caller may see only their own figures, and what they typed is not the name of a room they used in that
# window. One sentence for a wrong name, a near one, a name two rooms have, a company with no room and a room
# they did not use: it is true of them all, and does not say which it was.
_NOTHING_OF_YOURS = ("Not available: there is nothing to show you for that group name in this period. The "
                     "name may not be the registered one, or you may have no AI usage of your own there. Ask "
                     "for ONE group, by its name exactly as it is registered.")
_PEOPLE_UNREAD = "Not available: the people of this company could not be read, so nobody was looked up."
_SEARCH_FAILED = "Not available: the name could not be looked up."
_FROM_FIRST_TURN = "the acquisition vs service split is measured from this contact's first turn"
_NO_RANGE = ("Not available: a date range needs two YYYY-MM-DD dates with date_from no later than "
             f"date_to and no more than {MAX_WINDOW_DAYS} days apart (date_to empty means the same day).")
_NOT_COME_YET = "Not available: those days have not come yet, so nothing was measured in them."
_NO_WINDOW_FOR_ONE = ("the ledger has no per-identity query that takes a window,"
                      " so a narrowed figure here would be a guess")
_NOT_SPLIT = "not measured — the entry date could not be read"

_BY_STAGE = frozenset({"stage", "persona", "layer"})
_BY_PERSON = frozenset({"user", "contact", "turn", "acquisition"})


class SpendReads(Protocol):
    """The reads of :class:`~cogno_meter.ledger.UsageEventStore` these reports make. Each is asked for ONE
    company, and must hold no row of another."""

    async def by_stage(self, tenant_id: str, *, period: Optional[str] = None,
                       since: Optional[float] = None) -> "list[StageUsage]": ...

    async def top_identities(self, tenant_id: str, *, period: Optional[str] = None,
                             since: Optional[float] = None, limit: int) -> "list[dict]": ...

    async def daily_spend_brl(self, *, tenant_id: str, identity_id: Optional[str] = None,
                              window_s: float = _DAY_S) -> Optional[float]: ...

    async def identity_spend_summary(self, tenant_id: str, identity_id: str, *,
                                     onboarded_at: Optional[datetime]) -> IdentitySpend: ...

    async def spend_breakdown(self, tenant_id: str, *, granularity: str, since: float, until: float,
                              limit: int, tz_name: str = "UTC", identity_id: Optional[str] = None,
                              room_prefix: Optional[str] = None,
                              by_model: bool = False) -> SpendBreakdown: ...


class PeopleDirectory(Protocol):
    async def list_identities(self, tenant_id: str) -> "Sequence[Any]":
        """The people of ONE company, each with ``user_id`` and ``label``. One that also has a
        ``tenant_id``, and it is another company's, is left out."""
        ...


class RoomDirectory(Protocol):
    async def list_groups(self, tenant_id: str) -> "Sequence[Any]":
        """The shared rooms of ONE company, each with ``tenant_id``, ``group_id`` and ``name``. One that
        does not say it is this company's is left out."""
        ...


OnboardedAtOf = Callable[[str, str], Awaitable[Optional[datetime]]]


class _NoLedger(Exception):
    """There is no ledger to read."""


class _Unusable(Exception):
    """A read answered something that cannot be reported."""


class _OpenSum(_Unusable):
    """The lines of a cut do not make its total, or the parts of a line do not make the line."""


@dataclass(frozen=True)
class _Scope:
    """Whose rows a report is made of."""

    tenant_id: str
    everyone: bool                       # the caller sees every person of the company
    identity_id: Optional[str]           # None = the whole company

    def __post_init__(self) -> None:
        if not self.everyone and not self.identity_id:
            raise _Unusable                                # one's own figures, of nobody: everybody's


@dataclass(frozen=True)
class _Stretch:
    """From ``since`` up to now, and the name a header gives it."""

    label: str
    since: float


def rolling_24h_label(maintenance: "Sequence[str] | frozenset[str]") -> str:
    """The name of the daily ceiling's number. It leaves the maintenance stages out, and the figures below
    it do not: unnamed, the two disagree with nothing to say why."""
    apart = ", ".join(sorted(maintenance))
    return "Spend, last 24 hours" + (f", excluding maintenance ({apart})" if apart else "")


class CostReports:
    """The cost reports, one company at a time.

    * ``ledger``: the store. With ``None`` every report answers that there is none.
    * ``reach_of``: whose figures a role may see (:mod:`cogno_meter.reports.access`).
    * ``rules``: the same :class:`~cogno_meter.ledger.LedgerRules` the store was given.
    * ``tz_name``: the zone "today" and a day are read in; a callable is asked on every report.
    * ``people``, ``rooms``: the directories that give the names. ``room_prefix_of(tenant_id, room)`` is
      what the sessions of a room start with, for the reports of one room.
    * ``search_name``, ``search_room_name``: how near the typed name of a person, and of a room, may be
      (:mod:`cogno_meter.reports.names`). Two, because the near name of a room is a slip of the finger and
      the near name of a person may be somebody else. ``near=False`` tells them that who asks sees only
      their own figures.
    * ``onboarded_at_of(tenant_id, identity_id)``: the instant a contact became a customer, or ``None``.
    * ``clock``, ``numbers``, ``labels``: the instant a window is measured from, how the figures are
      written, and the words used where there is no name.

    Three options loosen it, and only the literal ``True`` arms them:

    * ``raw_ids``: the id of a person, a conversation or a room is written as the store has it. Unsafe:
      in a deployment over a messaging channel those ids are phone numbers and chat addresses, and the
      reader of a report is often a language model.
    * ``unread_directory_is_empty``: a directory or an entry date that could not be read counts as one that
      is empty. Unsafe: a store that is down is then reported as "nobody by that name" and "no groups".
    * ``list_rooms_when_unknown``: a room name nobody has is answered, to who sees everybody, with the names
      that are registered."""

    def __init__(self, ledger: "Optional[SpendReads]", *, reach_of: "Optional[ReachOf]",
                 rules: LedgerRules, tz_name: "Union[str, Callable[[], str]]",
                 people: "Optional[PeopleDirectory]" = None, rooms: "Optional[RoomDirectory]" = None,
                 room_prefix_of: "Optional[Callable[[str, Any], str]]" = None,
                 search_name: "Optional[SearchName]" = None,
                 search_room_name: "Optional[SearchName]" = None,
                 onboarded_at_of: "Optional[OnboardedAtOf]" = None,
                 clock: "Callable[[], float]" = time.time, numbers: str = NUMBERS_EN,
                 labels: ReportLabels = ReportLabels(), raw_ids: bool = False,
                 unread_directory_is_empty: bool = False,
                 list_rooms_when_unknown: bool = False) -> None:
        for switch, name in ((raw_ids, "raw_ids"),
                             (unread_directory_is_empty, "unread_directory_is_empty"),
                             (list_rooms_when_unknown, "list_rooms_when_unknown")):
            check_switch(switch, name)
        self._ledger = ledger
        self._reach_of = reach_of
        self._rules = rules
        self._tz_name = tz_name
        self._people = people
        self._rooms = rooms
        self._room_prefix_of = room_prefix_of
        self._search_name = search_name
        self._search_room_name = search_room_name
        self._onboarded_at_of = onboarded_at_of
        self._clock = clock
        self._numbers = check_style(numbers)
        self._labels = labels
        self._raw_ids = raw_ids
        self._unread_is_empty = unread_directory_is_empty
        self._list_rooms = list_rooms_when_unknown

    def reach(self, role: Any) -> Reach:
        """How far ``role`` sees here."""
        return read_reach(self._reach_of, role)

    # ── the two questions ─────────────────────────────────────────────────────────────────
    async def report(self, *, tenant_id: str, role: str, caller_id: str = "",
                     dimension: str = "summary", period_days: int = 7, user_id: Optional[str] = None,
                     person: Optional[str] = None, granularity: str = "", period: str = "",
                     limit: int = 0, by: str = "", group: str = "", date_from: str = "",
                     date_to: str = "", group_said: str = "") -> ReportAnswer:
        """A report in text. With a ``granularity`` it is the window cut that way, and the answer has its
        figures too (:meth:`figures`); without one, ``dimension`` picks the breakdown by stage
        (``stage``), one person's profile or the largest spenders (``user``), or the summary.

        A report asked for about a person is about that person, or is refused: to who sees everybody the
        summary and the breakdown by stage are the company's, and a person named in them is a refusal.

        So is a ``group`` in any report without a ``granularity``: none of them reads one room. ``period``,
        ``date_from`` and ``date_to`` are the window of the company's reports when it runs up to now, and a
        refusal when it ends before. They are a refusal too in one's own summary and breakdown by stage,
        which add up a whole history. ``by`` and ``limit`` are the shape of a cut, and change nothing here."""
        if granularity and str(granularity).strip():
            return await self.figures(
                tenant_id=tenant_id, role=role, caller_id=caller_id, granularity=granularity,
                period=period, period_days=period_days, limit=limit, user_id=user_id, person=person,
                by=by, group=group, date_from=date_from, date_to=date_to, group_said=group_said)
        try:
            scope = await self._admit(tenant_id, role, caller_id, user_id, person)
            if isinstance(scope, ReportAnswer):
                return scope
            asked = str(dimension).lower()
            if _is_asked_for(group):
                return refused(_NOT_OF_A_GROUP)
            if asked in _BY_PERSON and scope.identity_id is not None:
                return await self._profile(scope.tenant_id, scope.identity_id, period_days)
            if scope.everyone and scope.identity_id is not None:
                return refused(_COMPANY_ONLY)
            stretch = self._up_to_now(scope, period, period_days, date_from, date_to)
            if isinstance(stretch, ReportAnswer):
                return stretch
            if asked in _BY_PERSON:
                return await self._largest_spenders(scope, stretch)
            if asked in _BY_STAGE:
                return await self._by_stage(scope, period_days, stretch)
            return await self._summary(scope, period_days, stretch)
        except _NoLedger:
            return unread(_NO_LEDGER)
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            return _failed(exc)

    async def figures(self, *, tenant_id: str, role: str, caller_id: str = "", granularity: str = "",
                      period: str = "", period_days: int = 0, limit: int = 0,
                      user_id: Optional[str] = None, person: Optional[str] = None, by: str = "",
                      group: str = "", date_from: str = "", date_to: str = "",
                      group_said: str = "") -> ReportAnswer:
        """The window cut by ``granularity``, as figures in ``data`` and as their text.

        ``data`` is ``{"kind": "ai_cost", "currency": "BRL", "granularity", "by", "scope", "whose",
        "period": {"name", "label", "first_day", "last_day", "tz"}, "is_time_series", "total": {"tokens",
        "cost_brl", "calls"}, "points": [{"key", "label", "tokens", "cost_brl", "calls", "series"?,
        "series_more"?}], "points_total", "line_cap", "more", "loose", "message_count"}``, not rounded.
        ``more`` is what the lines left out add up to, and ``series_more`` the same of the parts of a line.

        ``date_from`` and ``date_to`` win over ``period``, and ``period`` over ``period_days``. Every window
        ends today: ``last_day`` is never a day that has not come yet. ``group`` is the registered name of one
        room, and ``group_said`` what the person wrote, for ``search_room_name``. A room which that search says
        was left out is not read; without it nobody reads the sentence."""
        try:
            scope = await self._admit(tenant_id, role, caller_id, user_id, person)
            if isinstance(scope, ReportAnswer):
                return scope
            cut = text_of(granularity).lower() or DEFAULT_GRANULARITY
            split = text_of(by).lower()
            split = "" if split == cut else split          # split by what the cut already is: the cut
            wrong = _not_a_cut(cut, split)
            if wrong is not None:
                return wrong
            ledger = self._store()
            one_room = _is_asked_for(group)                # a blank name is one nobody has
            by_room = one_room or cut in GROUP_GRANULARITIES
            registry = self._rooms if by_room else None
            if by_room and registry is None:
                return refused(_NO_ROOMS)
            window = self._window(period, period_days, date_from, date_to, self._clock())
            if isinstance(window, ReportAnswer):           # before a room is read
                return window
            prefix: Optional[str] = None
            room_names: "Optional[dict[str, str]]" = None
            if registry is not None:
                rooms = await self._registered_rooms(scope.tenant_id, registry)
                if one_room:
                    resolved = await self._prefix_of_room(ledger, scope, window, text_of(group), group_said,
                                                          rooms)
                    if isinstance(resolved, ReportAnswer):
                        return resolved
                    prefix = resolved
                room_names = rooms if rooms is None else {i: str(r.name or "") for i, r in rooms.items()}
            cap = whole(limit) or 0
            if cap <= 0:
                cap = DEFAULT_MESSAGE_LINES if cut == "message" else MAX_COST_LINES
            asked = (ledger, scope, cut, split, window, min(cap, MAX_COST_LINES), prefix, room_names)
            try:
                data = await self._read(*asked)
            except _OpenSum:                               # written to in the middle of the read: once more
                data = await self._read(*asked)
            if one_room and not scope.everyone and not data["total"]["calls"]:
                return refused(_NOTHING_OF_YOURS)
            return measured(render(data, self._numbers), data)
        except _NoLedger:
            return unread(_NO_LEDGER)
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            return _failed(exc)

    def _store(self) -> SpendReads:
        if self._ledger is None:
            raise _NoLedger
        return self._ledger

    # ── who may see what ──────────────────────────────────────────────────────────────────
    async def _admit(self, tenant_id: str, role: str, caller_id: str, user_id: Optional[str],
                     person: Optional[str]) -> "Union[_Scope, ReportAnswer]":
        """The one door: whose rows this caller's report is made of, or a refusal."""
        reach = self.reach(role)
        if reach is not Reach.EVERYONE and reach is not Reach.OWN:
            return refused(_ACCESS_DENIED)
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return refused(_NO_COMPANY)
        named: "Union[str, ReportAnswer]" = text_of(user_id)
        own = text_of(caller_id)
        if reach is Reach.OWN and not own:
            return refused(_NO_IDENTITY)
        if any(given is not None and not text_of(given) for given in (user_id, person)):
            return refused(_BLANK_PERSON)
        if not named and person is not None:
            named = await self._person_named(tenant_id, text_of(person), near=reach is Reach.EVERYONE)
        if reach is Reach.OWN:
            return _Scope(tenant_id, False, own) if named in ("", own) else refused(_OWN_COSTS_ONLY)
        return named if isinstance(named, ReportAnswer) else _Scope(tenant_id, True, named or None)

    async def _person_named(self, tenant_id: str, name: str, *, near: bool) -> "Union[str, ReportAnswer]":
        people = await self._names_of_people(tenant_id)
        if people is None:
            return unread(_PEOPLE_UNREAD)
        found = self._find(self._search_name, name, list(people.items()), near=near)
        if isinstance(found, ReportAnswer):
            return found
        if found.outcome == SURE:
            return found.id
        written = _written(found.options)
        offered = list(dict.fromkeys(written))
        if not offered:
            return refused("Not available: no one by that name was found. Give the exact name or the "
                           "user_id.")
        # one name that several people have is no choice to offer, and neither is the name that was typed
        if len(offered) > MAX_OFFERED_PEOPLE or (len(written) > 1 and (
                len(offered) == 1 or any(same_name(label, name) for label in offered))):
            return refused("Not available: more than one person matches that name — narrow it, or give "
                           "the user_id.")
        return refused(f"Not available: No exact match for {echo(name)!r}. Did you mean "
                       f"{', '.join(offered)}? Confirm with the user — do not guess.")

    @staticmethod
    def _find(search_name: "Optional[SearchName]", name: str, entries: "list[tuple[str, str]]", *,
              near: bool, said: str = "", rooms: bool = False) -> "Union[Found, ReportAnswer]":
        try:
            return find_by_name(name, entries, search_name, said=said, near=near, rooms=rooms)
        except NameSearchFailed as exc:
            logger.warning("event=report_name_search_failed error=%s", exc.error_class)
            return unread(_SEARCH_FAILED)

    # ── the directories ───────────────────────────────────────────────────────────────────
    async def _names_of_people(self, tenant_id: str) -> "Optional[dict[str, str]]":
        """``{id: name}``; ``{}`` with no directory, and ``None`` when it could not be read."""
        if self._people is None:
            return {}
        try:
            members = await self._people.list_identities(tenant_id)
            return {str(m.user_id): str(m.label or "") for m in members or ()
                    if m.user_id and getattr(m, "tenant_id", tenant_id) == tenant_id}
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            return self._directory_unread("people", exc)

    async def _registered_rooms(self, tenant_id: str,
                                directory: RoomDirectory) -> "Optional[dict[str, Any]]":
        """``{id: room}``, or ``None`` when the registry could not be read."""
        try:
            return {str(r.group_id): r for r in await directory.list_groups(tenant_id) or ()
                    if r.group_id and getattr(r, "tenant_id", None) == tenant_id}
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            return self._directory_unread("rooms", exc)

    def _directory_unread(self, directory: str, exc: Exception) -> "Optional[dict[str, Any]]":
        logger.warning("event=report_directory_unread directory=%s error=%s", directory,
                       type(exc).__name__)
        return {} if self._unread_is_empty else None

    @staticmethod
    async def _rooms_used(ledger: SpendReads, scope: _Scope, window: CostWindow,
                          rooms: "dict[str, Any]") -> "dict[str, Any]":
        """Of ``rooms``, the ones where the person of ``scope`` has usage of their own in ``window``. It is
        one read, whatever was typed and however many rooms there are."""
        own = await ledger.spend_breakdown(
            scope.tenant_id, granularity="group", since=window.since, until=window.until,
            tz_name=window.tz_name, identity_id=scope.identity_id, room_prefix=None, limit=MAX_OWN_ROOMS)
        used = {group.key for group in own.groups}
        return {room_id: room for room_id, room in rooms.items() if room_id in used}

    async def _prefix_of_room(self, ledger: SpendReads, scope: _Scope, window: CostWindow, name: str,
                              said: str, rooms: "Optional[dict[str, Any]]") -> "Union[str, ReportAnswer]":
        """What the sessions of the room called ``name`` start with.

        For who sees only their own figures the rooms they did not use are dropped before any name is
        compared, and everything but a sure one is the same answer: a search that failed too, because a
        sentence of its own would say that this name is not like the others."""
        if self._room_prefix_of is None:
            return refused(_NO_ROOMS)
        if rooms is None:
            return unread(_ROOMS_UNREAD)
        if not scope.everyone:
            rooms = await self._rooms_used(ledger, scope, window, rooms)
        found = self._find(self._search_room_name, name, [(i, str(r.name or "")) for i, r in rooms.items()],
                           near=scope.everyone, said=text_of(said), rooms=True)
        if isinstance(found, Found) and found.outcome == SURE:
            prefix = self._room_prefix_of(scope.tenant_id, rooms[found.id])
            if not text_of(prefix):                        # a blank one is every session of the company
                raise _Unusable
            return prefix
        if not scope.everyone:
            return refused(_NOTHING_OF_YOURS)
        if isinstance(found, ReportAnswer):
            return found
        if found.outcome == LEFT_OUT:                      # its figures would be the opposite of the question
            name = one_line(rooms[found.id].name or "").strip()
            return refused(f"Not available: the user asked to leave «{name}» OUT. This report reads one "
                           "group or all of them together, and cannot leave one out. Tell the user so, and "
                           "ask which ONE group they want to see.")
        if len(found.options) > 1:
            return refused(f"Not available: several registered groups match that name: "
                           f"{_listed(found.options)}. Ask which one, by its registered name.")
        if found.outcome == ASK:
            return refused(f"Not available: no registered group has exactly that name. The closest is "
                           f"{_listed(found.options)}: ask whether that is the group.")
        registered = _listed(sorted((str(r.name or "") for r in rooms.values()),
                                    key=lambda label: (" ".join(fold(label).split()), label)))
        if not registered:
            return refused("Not available: this business has no registered groups.")
        return refused("Not available: no registered group has that name."
                       + (f" Registered groups: {registered}." if self._list_rooms else ""))

    # ── the window, cut ───────────────────────────────────────────────────────────────────
    def _window(self, period: str, period_days: Any, date_from: str, date_to: str,
                now: float) -> "Union[CostWindow, ReportAnswer]":
        tz_name = self._tz_name if isinstance(self._tz_name, str) else self._tz_name()
        zone_of = self._rules.zone_of
        if text_of(date_from):
            if is_yet_to_come(date_from, now=now, tz_name=tz_name, zone_of=zone_of):
                return refused(_NOT_COME_YET)
            return resolve_explicit_window(
                date_from, date_to, now=now, tz_name=tz_name, zone_of=zone_of) or refused(_NO_RANGE)
        return resolve_cost_window(period, now=now, tz_name=tz_name, period_days=period_days,
                                   zone_of=zone_of) or refused(
            f"Unknown period '{echo(period)}'. Use one of: {', '.join(COST_WINDOWS)} — or period_days "
            "for the last N days (default: last 7 days).")

    def _up_to_now(self, scope: _Scope, period: str, period_days: Any, date_from: str,
                   date_to: str) -> "Union[_Stretch, ReportAnswer]":
        """The window of a report whose reads have a start and no end: they go up to now."""
        now = self._clock()
        if not any(text_of(given) for given in (period, date_from, date_to)):
            return _Stretch(period_label(period_days), period_cutoff(period_days, now=now))
        if text_of(date_to) and not text_of(date_from):
            return refused(_NO_RANGE)
        window = self._window(period, period_days, date_from, date_to, now)
        if isinstance(window, ReportAnswer):
            return window
        if not scope.everyone or window.until < now:
            return refused(_NOT_OF_THOSE_DAYS)
        return _Stretch(window.label, window.since)

    async def _read(self, ledger: SpendReads, scope: _Scope, cut: str, split: str, window: CostWindow,
                    cap: int, prefix: Optional[str],
                    room_names: "Optional[dict[str, str]]") -> "dict[str, Any]":
        timed = cut in TIME_GRANULARITIES
        found = await ledger.spend_breakdown(
            scope.tenant_id, granularity=cut, since=window.since, until=window.until,
            tz_name=window.tz_name, identity_id=scope.identity_id, room_prefix=prefix, limit=cap,
            by_model=bool(split) and not timed)
        if not adds_up(found, cap):
            raise _OpenSum
        everybody = scope.identity_id is None
        show_person = cut == "message" and everybody
        named = show_person or cut in ("group_member", "user") or (scope.everyone and not everybody)
        names = LineNames(labels=self._labels, stages=self._rules.stages,
                          tz=self._rules.zone_of(window.tz_name),
                          people=await self._names_of_people(scope.tenant_id) if named else {},
                          rooms=room_names, raw_ids=self._raw_ids)
        reach, whose = "own", "your own usage"
        if scope.everyone:
            reach, whose = (("tenant", f"whole tenant '{scope.tenant_id}'") if everybody
                            else ("contact", f"contact '{names.person(scope.identity_id)}'"))
        total = spent(found)
        data: "dict[str, Any]" = {
            "kind": "ai_cost", "currency": "BRL", "granularity": cut, "by": split, "scope": reach,
            "whose": whose,
            "period": {"name": window.name, "label": window.label,
                       "first_day": window.first_day.isoformat(),
                       "last_day": window.last_day.isoformat(), "tz": window.tz_name},
            "is_time_series": timed,
            "total": {"tokens": total.tokens, "cost_brl": total.cost_brl, "calls": total.calls},
            "points": [], "points_total": 0, "line_cap": cap, "more": None, "loose": None,
            "message_count": found.group_count}
        if not total.calls:
            return data
        shown = models_only(found.groups, cut)
        lines = found.group_count - (len(found.groups) - len(shown))
        filled = with_empty_buckets(found.groups, cut, window, cap=cap)
        if filled is not None:
            shown, lines = filled
        for group in shown:
            point = point_of(group, cut, names, show_person=show_person)
            if split:
                parts, unread_parts = group.by_model, 0
                if timed:
                    read = await self._bucket_parts(ledger, scope, group, cut, split, window, prefix)
                    parts, unread_parts = read.groups, read.group_count - len(read.groups)
                elif not same_figures(parts, group):
                    raise _OpenSum
                point["series"] = [point_of(part, split, names) for part in models_only(parts, split)]
                rest = remainder(point, None, point["series"], unread_parts)
                if rest is not None and (rest["tokens"] or rest["cost_brl"]):
                    point["series_more"] = rest
            data["points"].append(point)
        if found.loose_calls:
            data["loose"] = {"tokens": usable_number(found.loose_tokens, "loose_tokens"),
                             "cost_brl": usable_number(found.loose_cost_brl, "loose_cost_brl"),
                             "calls": found.loose_calls}
        data["points_total"] = lines
        data["more"] = remainder(data["total"], data["loose"], data["points"], lines - len(shown))
        return data

    async def _bucket_parts(self, ledger: SpendReads, scope: _Scope, line: SpendGroup, cut: str, split: str,
                            window: CostWindow, prefix: Optional[str]) -> SpendBreakdown:
        """One time bucket cut by ``split``: the same person and the same room, on its own stretch."""
        since, until = bucket_bounds(line.key, cut, window, zone_of=self._rules.zone_of)
        parts = await ledger.spend_breakdown(
            scope.tenant_id, granularity=split, since=since, until=until, tz_name=window.tz_name,
            identity_id=scope.identity_id, room_prefix=prefix, limit=MAX_COST_LINES)
        if not adds_up(parts, MAX_COST_LINES) or not same_figures([parts], line):
            raise _OpenSum
        return parts

    # ── the reports that are not a cut ────────────────────────────────────────────────────
    async def _spend_of(self, tenant_id: str, identity_id: Optional[str],
                        onboarded_at: Optional[datetime] = None) -> IdentitySpend:
        """Everything the ledger has about ONE person, checked to be about them."""
        if not identity_id:
            raise _Unusable
        spend = await self._store().identity_spend_summary(tenant_id, identity_id,
                                                           onboarded_at=onboarded_at)
        if (spend.tenant_id, spend.identity_id) != (tenant_id, identity_id):
            raise _Unusable
        return spend

    async def _last_24h(self, tenant_id: str, identity_id: Optional[str]) -> str:
        """The daily ceiling's number, or the statement that it could not be read."""
        try:
            figure = money(usable_number(await self._store().daily_spend_brl(
                tenant_id=tenant_id, identity_id=identity_id, window_s=_DAY_S), "daily_spend_brl"),
                self._numbers)
        except Exception as exc:                           # noqa: BLE001 — this line says it; the rest stands
            logger.warning("event=report_last_day_unread error=%s", type(exc).__name__)
            figure = "unavailable — the ledger read failed (not a zero)"
        return f"- **{rolling_24h_label(self._rules.stages.maintenance)}**: {figure}"

    async def _summary(self, scope: _Scope, period_days: Any, stretch: _Stretch) -> ReportAnswer:
        """The headline: the company's over the window, or the caller's own over their whole history."""
        ledger, n = self._store(), self._numbers
        if not scope.everyone:
            tokens, cost = _figures(await self._spend_of(scope.tenant_id, scope.identity_id),
                                    "tokens", "cost_brl")
            return measured("\n".join([
                "📊 AI Token Cost & Consumption Summary (your own usage, entire history):",
                whole_history_note(period_days, _NO_WINDOW_FOR_ONE),
                await self._last_24h(scope.tenant_id, scope.identity_id),
                f"- **Total Billable Tokens**: {count(tokens, n)}",
                f"- **Total Provider Cost**: {money(cost, n)}"]))
        window = stretch.label
        stages = await ledger.by_stage(scope.tenant_id, since=stretch.since)
        rows = [_figures(stage, "total_tokens", "provider_cost_brl") for stage in stages]
        return measured("\n".join([
            f"📊 AI Token Cost & Consumption Summary (Tenant: {scope.tenant_id}, {window}):",
            await self._last_24h(scope.tenant_id, None),
            f"- **Billable Tokens ({window})**: {count(sum(row[0] for row in rows), n)}",
            f"- **Provider Cost ({window})**: {money(sum(row[1] for row in rows), n)}"]))

    async def _by_stage(self, scope: _Scope, period_days: Any, stretch: _Stretch) -> ReportAnswer:
        """By stage: the company's over the window, or the caller's own over their whole history. The
        ledger's windowed read by stage takes no person, so a window for one would be everybody's."""
        ledger, n = self._store(), self._numbers
        if not scope.everyone:
            own = (await self._spend_of(scope.tenant_id, scope.identity_id)).by_stage
            if not own:
                return measured("No token consumption recorded for you yet, in the entire history.")
            lines = ["🧩 AI Token Breakdown by Stage (your own usage, entire history):",
                     whole_history_note(period_days, _NO_WINDOW_FOR_ONE)]
            for part in own:
                tokens, cost = _figures(part, "tokens", "cost_brl")
                lines.append(f"- **{one_line(part.stage)}**: {count(tokens, n)} tokens | {money(cost, n)}")
            return measured("\n".join(lines))
        window = stretch.label
        stages = await ledger.by_stage(scope.tenant_id, since=stretch.since)
        if not stages:
            return measured(f"No token consumption recorded by stage/persona for tenant "
                            f"'{scope.tenant_id}' in the {window}.")
        lines = [f"🧩 AI Token Breakdown by Stage/Persona (Tenant: {scope.tenant_id}, {window}):"]
        for used in stages:
            tokens, cost, calls = _figures(used, "total_tokens", "provider_cost_brl", "count")
            lines.append(f"- **{one_line(used.stage)}** ({one_line(used.model)}): {count(tokens, n)} "
                         f"tokens across {calls} calls | {money(cost, n)}")
        return measured("\n".join(lines))

    async def _largest_spenders(self, scope: _Scope, stretch: _Stretch) -> ReportAnswer:
        ledger, n, window = self._store(), self._numbers, stretch.label
        top = await ledger.top_identities(scope.tenant_id, since=stretch.since, limit=TOP_SPENDERS)
        if not top:
            return measured(f"No per-user token consumption recorded for tenant "
                            f"'{scope.tenant_id}' in the {window}.")
        people = None if self._raw_ids else await self._names_of_people(scope.tenant_id)
        lines = [f"👥 Top {TOP_SPENDERS} Spenders in Tenant '{scope.tenant_id}' ({window}):"]
        for row in top:
            lines.append(f"- User '{self._who(people, row['identity_id'])}': "
                         f"{count(usable_number(row['total_tokens'], 'total_tokens'), n)} tokens | "
                         f"{money(usable_number(row['spend_brl'], 'spend_brl'), n)}")
        return measured("\n".join(lines))

    def _who(self, people: "Optional[dict[str, str]]", identity_id: Any) -> str:
        return str(identity_id) if self._raw_ids else person_name(people, identity_id, self._labels)

    async def _profile(self, tenant_id: str, identity_id: str, period_days: Any) -> ReportAnswer:
        """One person over their whole history."""
        n = self._numbers
        onboarded_at, dated = None, True
        if self._onboarded_at_of is not None:
            try:
                onboarded_at = await self._onboarded_at_of(tenant_id, identity_id)
            except Exception as exc:                       # noqa: BLE001 — logged by its class
                dated = self._directory_unread("entry_date", exc) is not None
        spend = await self._spend_of(tenant_id, identity_id, onboarded_at)
        tokens, tokens_in, tokens_out, cost, acquired, acquired_tokens, kept = _figures(
            spend, "tokens", "tokens_in", "tokens_out", "cost_brl", "acquisition_cost_brl",
            "acquisition_tokens", "maintenance_cost_brl")
        split = [f"{money(acquired, n)} ({count(acquired_tokens, n)} tokens)", money(kept, n),
                 (self._labels.acquisition_dated if spend.acquisition_complete is True
                  else self._labels.acquisition_undated)] if dated else [_NOT_SPLIT] * 3
        people = None if self._raw_ids else await self._names_of_people(tenant_id)
        return measured("\n".join([
            f"👤 AI Financial Profile for Contact '{self._who(people, identity_id)}' (entire history):",
            whole_history_note(period_days, _FROM_FIRST_TURN),
            f"- Total Tokens: {count(tokens, n)} (In: {count(tokens_in, n)}, "
            f"Out: {count(tokens_out, n)})",
            f"- Total Cost: {money(cost, n)}", f"- Acquisition Cost: {split[0]}",
            f"- Maintenance Cost: {split[1]}", f"- Acquisition Status: {split[2]}"]))


def _is_asked_for(group: Any) -> bool:
    """Whether a room was asked for. A name of spaces was, and is not the whole company."""
    return group is not None and group != ""


def _not_a_cut(cut: str, split: str) -> Optional[ReportAnswer]:
    """The refusal of a cut, or of a split, that the ledger does not have."""
    if cut not in SPEND_GRANULARITIES:
        return refused(f"Unknown granularity '{echo(cut)}'. Use one of: "
                       f"{', '.join(SPEND_GRANULARITIES)} (default: {DEFAULT_GRANULARITY}).")
    if split and split not in SERIES_BY:
        return refused(f"Not available: the AI cost ledger cannot split by '{echo(split)}'. It can "
                       f"split a time cut by: {', '.join(SERIES_BY)}.")
    if split and cut not in MODEL_SPLIT_CUTS:
        return refused(f"Not available: a split by {split} applies to a time cut "
                       f"({', '.join(sorted(TIME_GRANULARITIES))}) or a persona/user/group cut; for "
                       f"one line per {split} use granularity '{split}'.")
    return None


def _figures(row: Any, *fields: str) -> "list[Any]":
    """The fields of a row, each of them a real amount."""
    return [usable_number(getattr(row, name), name) for name in fields]


def _written(names: "Sequence[str]") -> "list[str]":
    """Registered names as a sentence writes them: each on one line, and none that is blank."""
    return [name for name in (one_line(n).strip() for n in names) if name]


def _listed(names: "Sequence[str]") -> str:
    """Registered names as a sentence lists them: each once, at most :data:`MAX_LISTED_ROOMS`."""
    kept = list(dict.fromkeys(_written(names)))
    return ", ".join(f"«{name}»" for name in kept[:MAX_LISTED_ROOMS])


def _failed(exc: Exception) -> ReportAnswer:
    logger.warning("event=cost_report_failed error=%s", type(exc).__name__)
    return unread(f"Error executing token cost analytics ({COST_READ_FAILED}).")
