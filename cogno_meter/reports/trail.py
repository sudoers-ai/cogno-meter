"""
cogno_meter.reports.trail — the record of what was done in a company, read back for a person or a model.

:class:`TrailReports` walks an audit trail, newest first, over a window of hours. It names one company per
read, and a row that belongs to another spoils the read: a trail that mixes companies is not shown at all.

**What a line shows is a choice, and the default is the closed one.** A trail is full of people: who acted,
on whom, and a free text beside it. :class:`ClosedView` shows the action, the KIND of each party and the
fields of the detail that were listed by name. :class:`OpenView` shows the ids and the detail as they were
stored, for a reader who may see them.

**What was not read is said.** The window is applied row by row, a walk that stops at its limit of pages
says so, and so does a row with no readable time. Only an empty page is the end of a trail: a store may have
a page of its own, shorter than the one it was asked for.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence, Union

from cogno_meter.ledger.checks import check_switch, names
from cogno_meter.reports._text import echo, one_line, text_of, whole
from cogno_meter.reports.access import is_allowed
from cogno_meter.reports.answers import ReportAnswer, measured, refused, unread
from cogno_meter.reports.redact import redact_secrets

logger = logging.getLogger(__name__)

#: How many pages one read walks, each of three times the rows asked for.
MAX_PAGES = 10
#: The most rows a report lists, and the longest window: a year of hours.
MAX_TRAIL_ROWS = 200
MAX_TRAIL_HOURS = 8_784
#: The most of one detail an open view prints.
MAX_DETAIL = 1_000
#: The most of one field a closed view prints.
MAX_FIELD = 40
#: The code inside the one sentence a failed read answers with.
TRAIL_READ_FAILED = "audit_read_failed"
_UNAVAILABLE = "Audit log store is unavailable."

#: The kinds a party of a row is shown as. ``contact`` is what nothing else explains: an id nobody could
#: place is treated as a person's.
CONTACT, STAFF, PANEL_LOGIN, SYSTEM = "contact", "staff", "panel_login", "system"


class AuditTrail(Protocol):
    async def recent(self, tenant_id: str, *, limit: int, offset: int) -> "Sequence[Any]":
        """The rows of ONE company, newest first. Each has ``tenant_id``, ``action``, ``actor``,
        ``target``, ``detail`` and ``created_at`` (epoch seconds), and an ``id`` above zero or none. A page
        may be shorter than ``limit``; an empty one says that there is nothing from ``offset`` on."""
        ...


def matches_action(event: Any, query: str) -> bool:
    """Whether ``query`` is a piece of the row's ACTION, in any case. The action is written by code, so it
    names nobody. A blank ``query`` matches every row."""
    return text_of(query).casefold() in str(event.action or "").casefold()


def matches_action_or_whole_id(event: Any, query: str) -> bool:
    """:func:`matches_action`, or ``query`` is the WHOLE id of a party. Never a piece of one, and never a
    word of the detail: three digits of a phone number would tell whose it is."""
    wanted = text_of(query).casefold()
    return matches_action(event, query) or wanted in (text_of(event.actor).casefold(),
                                                      text_of(event.target).casefold())


@dataclass(frozen=True)
class ClosedView:
    """The kinds of the parties, and of the detail only the fields named here.

    * ``detail_keys``: the fields whose value comes from a closed vocabulary or is a count. Everything
      else in a detail is left out, and one that is not a JSON object is shown by its length.
    * ``system_actors``, ``system_prefixes``, ``login_prefixes``: the ids of the application's own actors,
      how the others of them start, and how the id of a login starts. An e-mail address is a login.
    * ``reference``: turns an id into what a line may show, to tell the same party in two rows. Without it
      a line shows the kind alone."""

    detail_keys: "tuple[str, ...]" = ()
    system_actors: "frozenset[str]" = frozenset()
    system_prefixes: "tuple[str, ...]" = ()
    login_prefixes: "tuple[str, ...]" = ()
    reference: "Optional[Callable[[str], str]]" = None

    def __post_init__(self) -> None:
        names(self.detail_keys, "detail_keys")
        actors = names(self.system_actors, "system_actors")
        object.__setattr__(self, "system_actors", frozenset(a.casefold() for a in actors))
        for name in ("system_prefixes", "login_prefixes"):
            prefixes = tuple(p.casefold() for p in sorted(names(getattr(self, name), name)))
            if "" in prefixes:
                raise ValueError("a blank prefix is the start of every id")
            object.__setattr__(self, name, prefixes)

    @property
    def legend(self) -> str:
        return f"; parties as class{':ref' if self.reference else ''}, detail as closed keys"

    def matches(self, event: Any, query: str) -> bool:
        return matches_action(event, query)

    def line(self, event: Any, staff_ids: "frozenset[str]" = frozenset()) -> str:
        parts = [f"- [{one_line(event.action)}]"]
        for label, party in (("Actor", event.actor), ("Target", event.target)):
            who = str(party or "")
            kind = self.kind_of(who, staff_ids)
            if kind:
                parts.append(f"{label}: {kind}" + (f":{self.reference(who)}" if self.reference else ""))
        detail = self.detail_of(str(event.detail or ""))
        return " ".join(parts + ([f"- {detail}"] if detail else []))

    def kind_of(self, party: str, staff_ids: "frozenset[str]" = frozenset()) -> str:
        """The kind of one party, or ``""`` for a row that has none."""
        who = text_of(party)
        low = who.casefold()
        if not who:
            return ""
        if low in self.system_actors or low.startswith(self.system_prefixes):
            return SYSTEM
        if "@" in who or low.startswith(self.login_prefixes):
            return PANEL_LOGIN
        return STAFF if who in staff_ids else CONTACT

    def detail_of(self, detail: str) -> str:
        """The listed fields of ``detail``, each a number, a boolean or a short text."""
        try:
            parsed = json.loads(detail) if detail else {}
        except (ValueError, RecursionError):
            parsed = None
        if not isinstance(parsed, dict):
            return f"detail_len={len(detail)}"
        kept: "dict[str, Any]" = {}
        for key in self.detail_keys:
            value = parsed.get(key)
            if isinstance(value, str):
                kept[key] = value[:MAX_FIELD]
            elif isinstance(value, (bool, int, float)):
                kept[key] = value
        return json.dumps(kept, ensure_ascii=False) if kept else ""


@dataclass(frozen=True)
class OpenView:
    """The parties by their id and the detail as ``detail_of`` returns it, with its secrets masked.

    Unsafe where the reader may not see every person of the company: the ids are printed, and ``query``
    finds a row by a WHOLE id, so it also answers whether that id is in the trail. ``detail_of`` is where
    the application takes out what must not be shown; without it no detail is. ``whole_detail=True`` prints
    a detail of any length, line breaks included."""

    detail_of: "Optional[Callable[[str], str]]" = None
    whole_detail: bool = False

    def __post_init__(self) -> None:
        check_switch(self.whole_detail, "whole_detail")

    @property
    def legend(self) -> str:
        return ""

    def matches(self, event: Any, query: str) -> bool:
        return matches_action_or_whole_id(event, query)

    def line(self, event: Any, staff_ids: "frozenset[str]" = frozenset()) -> str:
        target = f" [Target: {one_line(event.target)}]" if event.target else ""
        detail = self._shown(str(event.detail or ""))
        return (f"- [{one_line(event.action)}] Actor: {one_line(event.actor)}{target}"
                + (f" - {detail}" if detail else ""))

    def _shown(self, detail: str) -> str:
        if self.detail_of is None:
            return ""
        masked = redact_secrets(self.detail_of(detail))    # before it is cut: a mask reads to a line's end
        return masked if self.whole_detail else one_line(masked, MAX_DETAIL)


def _row_key(event: Any, at: float) -> "tuple[Any, ...]":
    """What makes two rows the same row: the store's id, or everything the row shows."""
    row_id = getattr(event, "id", 0)
    if isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0:
        return ("id", row_id)
    return ("row", str(event.action), str(event.actor), str(event.target), str(event.detail), at)


class _Mixed(Exception):
    """The trail answered with a row of another company."""


@dataclass
class _Walk:
    events: "list[Any]" = field(default_factory=list)
    read: int = 0
    capped: bool = True                  # stopped by the limit of pages: older rows were not read
    timeless: int = 0


class TrailReports:
    """The audit trail of a company, in text.

    ``may_read(role)`` answers the literal ``True`` for who may read a trail; no check, or any other
    answer, refuses. ``view`` is what a line shows. ``clock`` is what the window is measured back from."""

    def __init__(self, trail: "Optional[AuditTrail]", *, may_read: "Optional[Callable[[str], Any]]",
                 view: "Union[ClosedView, OpenView]" = ClosedView(),
                 clock: "Callable[[], float]" = time.time) -> None:
        self._trail = trail
        self._may_read = may_read
        self._view = view
        self._clock = clock

    async def read(self, *, tenant_id: str, role: str, query: str = "", period_hours: int = 24,
                   limit: int = 10, staff_ids: "frozenset[str]" = frozenset()) -> ReportAnswer:
        """The newest ``limit`` rows of the last ``period_hours`` that ``query`` finds.

        ``staff_ids`` are the ids of the company's own staff, for a closed view to tell them apart."""
        if not is_allowed(self._may_read, role):
            return refused("Access denied: audit logs are restricted to staff.")
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            return refused(_UNAVAILABLE)
        if self._trail is None:
            return unread(_UNAVAILABLE)
        hours = min(max(1, whole(period_hours) or 1), MAX_TRAIL_HOURS)
        most = min(max(1, whole(limit) or 1), MAX_TRAIL_ROWS)
        try:
            walk = await self._walk(self._trail, tenant_id, text_of(query),
                                    self._clock() - hours * 3600.0, most)
            return measured(self._written(walk, tenant_id, text_of(query), hours, most, staff_ids))
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            logger.warning("event=trail_report_failed error=%s", type(exc).__name__)
            return unread(f"Error querying tenant audit logs ({TRAIL_READ_FAILED}).")

    async def _walk(self, trail: AuditTrail, tenant_id: str, query: str, cutoff: float,
                    most: int) -> _Walk:
        page, walk = most * 3, _Walk()
        seen: "set[tuple[Any, ...]]" = set()
        for n in range(MAX_PAGES + 1):
            rows = await trail.recent(tenant_id, limit=page, offset=walk.read)
            if len(rows) == 0:
                walk.capped = False
                return walk
            if n == MAX_PAGES:                             # asked for only to know that there is more
                return walk
            walk.read += len(rows)
            for event in rows:
                if event.tenant_id != tenant_id:
                    raise _Mixed
                at = event.created_at
                if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
                    walk.timeless += 1
                    continue
                if at < cutoff:
                    walk.capped = False
                    return walk
                # The pages move by one when a row is written between two of them: no row twice.
                key = _row_key(event, at)
                if key in seen:
                    continue
                seen.add(key)
                if self._view.matches(event, query):
                    walk.events.append(event)
                    if len(walk.events) >= most:
                        walk.capped = False
                        return walk
        return walk

    def _written(self, walk: _Walk, tenant_id: str, query: str, hours: int, most: int,
                 staff_ids: "frozenset[str]") -> str:
        if not walk.read:
            return f"No audit events recorded for tenant '{tenant_id}'."
        notes = ""
        if walk.capped:
            notes += (f"\n(The search stopped after {walk.read} rows; older rows of the last {hours}h were "
                      "not read.)")
        if walk.timeless:
            notes += f"\n({walk.timeless} rows have no readable time and were left out.)"
        if not walk.events:
            what = f" matching '{echo(query)}'" if query else ""
            return f"No audit events{what} in the last {hours}h.{notes}"
        head = (f"System Audit Logs (Tenant: {tenant_id}, Top {len(walk.events)} events of the last "
                f"{hours}h{self._view.legend}):")
        return "\n".join([head, *(self._view.line(event, staff_ids) for event in walk.events)]) + notes
