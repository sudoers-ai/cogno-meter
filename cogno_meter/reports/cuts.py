"""
cogno_meter.reports.cuts — a window of the ledger, cut, as figures and as text.

Both come from one read: :func:`render` writes the text of the same figures a chart would draw, so the two
cannot disagree. The total is the ledger's own, added up apart from the lines, and what is not shown is
printed as a remainder: the lines and the remainder add up to it. A read whose lines cannot make its total
(:func:`adds_up`) is not reported at all.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any, Iterable, Mapping, Optional, Sequence

from cogno_meter._numbers import usable_number
from cogno_meter.ledger.breakdown import TIME_GRANULARITIES, SpendBreakdown, SpendGroup
from cogno_meter.ledger.rules import STAGE_KEY_CONVERSATION, STAGE_KEY_PREFIX, StageRules
from cogno_meter.reports._text import one_line
from cogno_meter.reports.figures import Spent, count, dust_free, money, spent

#: The cut of a request that names none.
DEFAULT_GRANULARITY = "day"
#: The most lines a report prints: a whole month of days fits. A longer cut says how many more there are
#: and what they cost.
MAX_COST_LINES = 31
#: How many messages the ``message`` cut shows when nobody says how many.
DEFAULT_MESSAGE_LINES = 10
#: What a line can be split by (``by=``).
SERIES_BY: "tuple[str, ...]" = ("model",)
#: The cuts that can be split: each time bucket is read again on its own stretch, and the other four carry
#: their parts from the rows of the line itself.
MODEL_SPLIT_CUTS: "frozenset[str]" = TIME_GRANULARITIES | frozenset(
    {"persona", "user", "group", "group_member"})

#: Each cut, one and many, as a header writes it.
UNIT_NAMES: "dict[str, tuple[str, str]]" = {
    "message": ("message", "messages"), "day": ("day", "days"),
    "session": ("conversation (session)", "conversations"),
    "persona": ("persona", "personas"), "user": ("user", "users"),
    "month": ("month", "months"), "week": ("week", "weeks"),
    "model": ("model", "models"), "group": ("group", "groups"),
    "group_member": ("person in a group", "people in groups")}

#: The cuts whose key is an ID: of a person, of a conversation, of a room. Any of them can be a phone
#: number or a chat address.
ID_CUTS: "frozenset[str]" = frozenset({"user", "group_member", "session", "group"})


@dataclass(frozen=True)
class ReportLabels:
    """The words a report uses where the ledger has no name to print."""

    #: A person the directory knows by no name.
    unnamed_person: str = "(no registered name)"
    #: A person whose name could not be read: the directory failed.
    unread_person: str = "(name not read)"
    #: A room the ledger has and the registry no longer does.
    removed_room: str = "(removed group)"
    #: A room whose name could not be read: the registry failed.
    unread_room: str = "(group name not read)"
    #: The steps of a turn that carry no persona.
    without_persona: str = "(conversation steps with no persona)"
    #: The two states of the split between acquiring a customer and keeping them.
    acquisition_dated: str = "Complete"
    acquisition_undated: str = "No entry date recorded"


def person_name(people: "Optional[Mapping[str, str]]", identity_id: Any, labels: ReportLabels) -> str:
    """A person by their registered name, never by their id. ``people`` is ``{id: name}``, or ``None`` when
    the directory could not be read."""
    if people is None:
        return labels.unread_person
    name = one_line(people.get(str(identity_id or "")) or "")
    return name if name.strip() else labels.unnamed_person


@dataclass
class LineNames:
    """How the lines of ONE report are named. ``people`` and ``rooms`` map an id to its registered name;
    ``None`` is a directory that could not be read."""

    labels: ReportLabels
    stages: StageRules
    tz: tzinfo
    people: "Optional[Mapping[str, str]]" = field(default_factory=dict)
    rooms: "Optional[Mapping[str, str]]" = field(default_factory=dict)
    raw_ids: bool = False
    _sessions: "dict[str, int]" = field(default_factory=dict)

    def person(self, identity_id: Any) -> str:
        return person_name(self.people, identity_id, self.labels)

    def room(self, room_id: str) -> str:
        if self.rooms is None:
            return self.labels.unread_room
        name = one_line(self.rooms.get(room_id) or "")
        return name if name.strip() else self.labels.removed_room

    def session(self, session_id: str) -> str:
        """A conversation by its number within this report: its id is often made of a person's address."""
        if self.raw_ids:
            return f"session '{session_id}'"
        return f"session {self._sessions.setdefault(session_id, len(self._sessions) + 1)}"

    def persona(self, key: str) -> str:
        if key == STAGE_KEY_CONVERSATION:
            return self.labels.without_persona
        if key.startswith(STAGE_KEY_PREFIX):
            stage = key[len(STAGE_KEY_PREFIX):]
            if stage in self.stages.system:
                return f"(system: {one_line(stage)})"
            return f"(stage: {one_line(stage)})" if stage else "(no persona and no stage recorded)"
        return one_line(key) or "(persona not recorded — older rows, or spend outside a persona's turn)"

    def line(self, group: SpendGroup, granularity: str, *, show_person: bool = False) -> str:
        """The name of one line of the cut."""
        if granularity == "message":
            when = datetime.fromtimestamp(group.at, self.tz).strftime("%Y-%m-%d %H:%M")
            who = [self.person(group.identity_id)] if show_person else []
            persona = one_line(group.persona_id) or "(not recorded)"
            return " · ".join([when, *who, f"persona {persona}", self.session(group.session_id)])
        if granularity == "session":
            return self.session(group.key) if group.key else "(no conversation — maintenance, outbound)"
        if granularity in ("user", "group_member"):
            return self.person(group.key)
        if granularity == "group":
            return self.room(group.key)
        if granularity == "persona":
            return self.persona(group.key)
        if granularity == "model":
            return one_line(group.key) or "(model not recorded)"
        return group.key

    def key(self, group: SpendGroup, granularity: str) -> Optional[str]:
        """The key of a line as data: ``None`` where it is an id, unless the ids were asked for."""
        return None if granularity in ID_CUTS and not self.raw_ids else group.key


def models_only(groups: "Sequence[SpendGroup]", granularity: str) -> "list[SpendGroup]":
    """Without the lines of a ``model`` cut that spent nothing: a row that is no call to a model. The total
    is not touched, so ``total.calls`` is the number of calls and not the sum of the lines'."""
    return [g for g in groups if granularity != "model" or g.tokens or g.cost_brl]


def point_of(group: SpendGroup, granularity: str, names: LineNames, *,
             show_person: bool = False) -> "dict[str, Any]":
    """One line as data."""
    figures = spent(group)
    return {"key": names.key(group, granularity),
            "label": names.line(group, granularity, show_person=show_person),
            "tokens": figures.tokens, "cost_brl": figures.cost_brl, "calls": figures.calls}


def _level(one: float, other: float) -> bool:
    """The same amount, but for the order its floats were added in."""
    return math.isclose(one, other, rel_tol=1e-9, abs_tol=1e-6)


def _sum(rows: "Iterable[Spent]") -> Spent:
    parts = list(rows)
    return Spent(sum(p.tokens for p in parts), sum(p.cost_brl for p in parts), sum(p.calls for p in parts))


def same_figures(rows: "Iterable[Any]", whole: Any) -> bool:
    """Whether ``rows`` add up to ``whole``: the parts of a line to the line."""
    parts, line = _sum(spent(row) for row in rows), spent(whole)
    return (parts.tokens, parts.calls) == (line.tokens, line.calls) and _level(parts.cost_brl, line.cost_brl)


def adds_up(found: SpendBreakdown, cap: int) -> bool:
    """Whether the lines, the rows that belong to none of them and the lines left out can make the total.

    A store may add up the total in one statement and read the lines in another. A turn written between the
    two, or an answer that lost a line, leaves figures that do not meet, and what is then left over is no
    remainder: it can be negative, or a day with spend that reads as a zero. The lines left out are only
    known by their number, so of them it is asked that there is a reason for them (the read stopped at
    ``cap``) and that the total still holds a call for each."""
    loose = Spent(usable_number(found.loose_tokens, "loose_tokens"),
                  usable_number(found.loose_cost_brl, "loose_cost_brl"),
                  usable_number(found.loose_calls, "loose_calls"))
    total, shown = spent(found), _sum([loose, *(spent(group) for group in found.groups)])
    hidden = usable_number(found.group_count, "group_count") - len(found.groups)
    level = _level(shown.cost_brl, total.cost_brl)
    if hidden <= 0:
        return (shown.tokens, shown.calls) == (total.tokens, total.calls) and level
    return (len(found.groups) >= cap and shown.tokens <= total.tokens
            and shown.calls + hidden <= total.calls and (level or shown.cost_brl < total.cost_brl))


def remainder(total: "Mapping[str, Any]", loose: "Optional[Mapping[str, Any]]",
              points: "Sequence[Mapping[str, Any]]", hidden: int) -> "Optional[dict[str, Any]]":
    """What the lines not shown add up to."""
    if hidden <= 0:
        return None
    apart = loose or {"tokens": 0, "cost_brl": 0.0}
    return {"count": hidden,
            "tokens": total["tokens"] - apart["tokens"] - sum(p["tokens"] for p in points),
            "cost_brl": max(0.0, dust_free(total["cost_brl"] - apart["cost_brl"]
                                           - sum(p["cost_brl"] for p in points)))}


def render(data: "Mapping[str, Any]", numbers: str) -> str:
    """The text of the figures."""
    def figures(line: "Mapping[str, Any]") -> str:
        return f"{count(line['tokens'], numbers)} tokens | {money(line['cost_brl'], numbers)}"

    granularity, whose, label = data["granularity"], data["whose"], data["period"]["label"]
    if not data["total"]["calls"]:
        return f"No AI spend recorded for {whose} in {label}."
    one, many = UNIT_NAMES[granularity]
    split = f", split by {UNIT_NAMES[data['by']][0]}" if data["by"] else ""
    head = f"💰 AI cost by {one}{split} — {whose}, {label}:"
    if granularity == "message":
        messages = data["message_count"]
        head = (f"💰 AI cost per message — {whose}, {label} "
                f"(the last {min(data['line_cap'], messages)} of {messages} messages):")
    lines = [head, f"- **Total**: {figures(data['total'])}"]
    for point in data["points"]:
        lines.append(f"- {point['label']}: {figures(point)}")
        lines += [f"  - {part['label']}: {figures(part)}" for part in point.get("series") or ()]
        rest = point.get("series_more")
        if rest:
            lines.append(f"  - … and {rest['count']} more {UNIT_NAMES[data['by']][rest['count'] != 1]}: "
                         f"{figures(rest)}")
    more, loose = data["more"], data["loose"]
    if more:
        lines.append(f"- … and {more['count']} more {many if more['count'] != 1 else one}: "
                     f"{figures(more)} (showing {len(data['points'])} of {data['points_total']}; "
                     f"the line cap is {data['line_cap']})")
    if loose:
        lines.append(f"- Not tied to any message (maintenance, outbound, re-indexing): {figures(loose)}")
    return "\n".join(lines)
