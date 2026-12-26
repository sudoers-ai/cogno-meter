"""
cogno_meter.reports.ask — from the arguments a model filled in to the one report that answers.

A tool that offers :class:`~cogno_meter.reports.costs.CostReports` to a language model has the same
questions to settle on every call: which cut, which window, whose words decide, and what may be said in a
room other people read. :func:`answer_cost_question` settles them, in this order:

1. the message names exactly one cut (:mod:`cogno_meter.reports.words`): that cut;
2. else ``dimension`` asks for a report that is not a cut, by stage or one person's profile: that report;
3. else ``granularity``, or the cut an old ``dimension`` names;
4. else a day by day breakdown.

The window follows the same rule: the message, then ``period``, then ``period_days``, then the last seven
days. A group and a window go to every report, and one that cannot be narrowed to them refuses. ``evidence`` says which of them decided, so a trace tells a model's choice from a correction of it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from cogno_meter.ledger.breakdown import SPEND_GRANULARITIES
from cogno_meter.ledger.checks import check_switch
from cogno_meter.reports._text import echo, text_of, whole
from cogno_meter.reports.access import Reach
from cogno_meter.reports.costs import CostReports
from cogno_meter.reports.cuts import DEFAULT_GRANULARITY, SERIES_BY
from cogno_meter.reports.windows import COST_WINDOWS, MAX_WINDOW_DAYS
from cogno_meter.reports.words import (CUT_OF_DIMENSION, DEFAULT_DIMENSIONS, PERSON_DIMENSIONS,
                                       PROFILE_DIMENSIONS, STAGE_DIMENSIONS, as_cut, as_window,
                                       granularity_from_text, is_person_cost_cut, window_from_text)

OK = "success"
ERROR = "error"
OUTPUT_FORMATS: "tuple[str, ...]" = ("text", "json")
#: The answer to a question about one person's spend in a room other people read. Whoever refuses it before
#: the tool is called says it with these words too.
PER_PERSON_COST_PRIVATE = ("Not available here: per-person AI cost is private — ask in a "
                           "direct message.")
#: The longest window of the two reports that are not a cut, in days.
_MAX_REPORT_DAYS = 30
#: The person cuts: in JSON their lines go without the key, which is an id.
_KEYED_BY_PERSON = frozenset({"user", "group_member"})
_DIMENSIONS = (STAGE_DIMENSIONS | PROFILE_DIMENSIONS | DEFAULT_DIMENSIONS | frozenset(CUT_OF_DIMENSION))


@dataclass(frozen=True)
class CostQuestion:
    """The arguments of one call. All of them are a model's, and none says who is asking.

    A ``user_id`` or a ``person`` that was not given is ``None``. A blank one is refused, and is never the
    whole company."""

    granularity: str = ""
    period: str = ""
    period_days: int = 0
    limit: int = 0
    dimension: str = ""
    user_id: Optional[str] = field(default=None, repr=False)
    by: str = ""
    format: str = ""
    group: str = field(default="", repr=False)
    person: Optional[str] = field(default=None, repr=False)
    date_from: str = ""
    date_to: str = ""


@dataclass(frozen=True)
class ToolAnswer:
    """What the tool returns. ``status`` is :data:`ERROR` only when the caller may not ask: "not available"
    is an answer."""

    status: str
    text: str = field(repr=False)
    evidence: "tuple[str, ...]" = ()


@dataclass(frozen=True)
class AskPolicy:
    """Two ways to be less strict, armed by the literal ``True``, and one sentence.

    * ``own_totals_in_rooms``: in a room, somebody who sees only their own figures gets their own total.
      Unsafe: it is one person's cost, and everybody there reads it.
    * ``raw_evidence``: the evidence repeats the arguments as they came, the name of a group among them.
      Unsafe where the evidence is stored: it is text somebody else wrote.
    * ``elsewhere``: what to add when the ledger has no such dimension: where the business keeps it."""

    own_totals_in_rooms: bool = False
    raw_evidence: bool = False
    elsewhere: str = ""

    def __post_init__(self) -> None:
        check_switch(self.own_totals_in_rooms, "own_totals_in_rooms")
        check_switch(self.raw_evidence, "raw_evidence")


def _known(value: str, alphabet: "tuple[str, ...]", raw: bool) -> str:
    """``value`` for the evidence: itself when it is one of ours."""
    if raw or value in alphabet or re.fullmatch(r"last_[0-9]{1,3}_days", value):
        return value
    return "other"


def _given(value: Any) -> Optional[str]:
    """What was typed, trimmed, or ``None`` for an argument that was not given."""
    return None if value is None else text_of(value)


def _is_day(value: str) -> bool:
    return re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is not None


async def answer_cost_question(reports: CostReports, question: CostQuestion, *,
                               tenant_id: str, role: str, caller_id: str, in_shared_room: bool,
                               said: str = "", policy: AskPolicy = AskPolicy()) -> ToolAnswer:
    """Answer one call of the tool.

    ``tenant_id``, ``role`` and ``caller_id`` come from the application's own session, never from the
    question. ``in_shared_room`` is whether other people read the answer: anything but the literal
    ``False`` counts as one. ``said`` is what the person wrote."""
    reach = reports.reach(role)
    if reach is not Reach.EVERYONE and reach is not Reach.OWN:
        return ToolAnswer(ERROR, "Access denied: staff only.", ("rbac_denied",))
    q, words = question, text_of(said)
    if in_shared_room is not False and (
            is_person_cost_cut(granularity=q.granularity, by=q.by, user_id=q.user_id, person=q.person,
                               dimension=q.dimension, said=words)
            or (reach is Reach.OWN and not policy.own_totals_in_rooms)):
        return ToolAnswer(OK, PER_PERSON_COST_PRIVATE, ("group_per_person_refused",))
    dimension, user_id, person = text_of(q.dimension).lower(), _given(q.user_id), _given(q.person)
    asked, heard = as_cut(text_of(q.granularity).lower()), granularity_from_text(words)
    evidence = [f"role={role}"]
    if dimension and dimension not in _DIMENSIONS and heard is None:
        return ToolAnswer(OK, f"Not available: the AI cost ledger has no '{echo(dimension)}' dimension. "
                              f"It records AI tokens and provider cost per: "
                              f"{', '.join(SPEND_GRANULARITIES)}; plus the reports 'stage' and "
                              f"'profile'.{policy.elsewhere}", (*evidence, "dimension_unavailable"))
    output = (text_of(q.format) or "text").lower()
    if output not in OUTPUT_FORMATS:
        return ToolAnswer(OK, f"Not available: format '{echo(output)}'. Use one of: "
                              f"{', '.join(OUTPUT_FORMATS)}.", (*evidence, "format_unavailable"))
    days = whole(q.period_days) or 0
    period, period_from = window_from_text(words) or "", "contact_words"
    if not period and text_of(q.period):
        period, period_from = as_window(text_of(q.period).lower()), "executor"
    elif not period:
        period_from = "executor_days" if days > 0 else "default"
    group = text_of(q.group) or q.group or ""              # one of spaces was asked for, and is refused
    date_from, date_to = text_of(q.date_from), text_of(q.date_to)
    by_stage, profile = dimension in STAGE_DIMENSIONS, dimension in PROFILE_DIMENSIONS
    if heard is None and (by_stage or profile
                          or (dimension in PERSON_DIMENSIONS and user_id and not asked)):
        answer = await reports.report(
            tenant_id=tenant_id, role=role, caller_id=caller_id, user_id=user_id,
            person=person, dimension="stage" if by_stage else "user", period=period, group=group,
            date_from=date_from, date_to=date_to,
            period_days=max(1, min(days or 7, _MAX_REPORT_DAYS)))
        return ToolAnswer(OK, answer.text, (*evidence, f"dim={dimension}"))

    cut, cut_from = DEFAULT_GRANULARITY, "default"
    if heard is not None:
        cut, cut_from = heard, "contact_words"
    elif asked:
        cut, cut_from = asked, "executor"
    elif dimension in CUT_OF_DIMENSION:
        cut, cut_from = CUT_OF_DIMENSION[dimension], "executor_dimension"
    by = text_of(q.by).lower()
    raw = policy.raw_evidence
    evidence += [f"granularity={_known(cut, SPEND_GRANULARITIES, raw)}", f"granularity_from={cut_from}",
                 f"period={_known(period, COST_WINDOWS, raw) if period else 'days'}",
                 f"period_from={period_from}"]
    if by:
        evidence.append(f"by={_known(by, SERIES_BY, raw)}")
    if group:
        evidence.append(f"group={group}" if raw else "group_given")
    if person:
        evidence.append("person_ignored_user_id_wins" if user_id else "scope_from=person")
    if date_from:
        to = date_to or date_from
        evidence.append(f"window_from=dates:{date_from}..{to}"
                        if raw or (_is_day(date_from) and _is_day(to)) else "window_from=dates")
    answer = await reports.figures(
        tenant_id=tenant_id, role=role, caller_id=caller_id, granularity=cut, period=period,
        period_days=max(0, min(days, MAX_WINDOW_DAYS)), limit=max(0, whole(q.limit) or 0),
        user_id=user_id, person=person, by=by, group=group, group_said=words, date_from=date_from,
        date_to=date_to)
    if output == "text":
        return ToolAnswer(OK, answer.text, tuple(evidence))
    return ToolAnswer(OK, answer.text if answer.data is None else _as_json(answer.data),
                      (*evidence, "format=json"))


def _as_json(data: "dict[str, Any]") -> str:
    if data["granularity"] in _KEYED_BY_PERSON:
        data = {**data, "points": [{k: v for k, v in point.items() if k != "key"}
                                   for point in data["points"]]}
    return json.dumps(data, ensure_ascii=False)
