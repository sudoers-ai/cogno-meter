"""
cogno_meter.ledger.breakdown — the ledger, read back: the shapes, and the one way to cut a window.

:func:`breakdown_events` is pure, over rows already narrowed to one company and one window. A store
that groups in SQL returns the same shapes, and this is what it is compared against.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Callable, Optional, Sequence

from cogno_meter.ledger.checks import MAX_INSTANT, check_count, check_number, check_summable
from cogno_meter.ledger.errors import LedgerRefused
from cogno_meter.ledger.events import brl
from cogno_meter.ledger.rules import LedgerRules, RoomRules


@dataclass
class StageUsage:
    """Usage added up by ``(stage, model)`` for one company."""

    stage: str
    model: str
    count: int
    total_tokens: int
    provider_cost_usd: float
    tokens_in: int = 0
    tokens_out: int = 0
    #: Each row converted at ITS OWN rate, then added: a month that spans a currency move is right.
    provider_cost_brl: float = 0.0
    is_lean: bool = False


@dataclass(frozen=True)
class StageSpend:
    """One stage's share of one person's spend."""

    stage: str
    tokens: int
    cost_brl: float


@dataclass(frozen=True)
class IdentitySpend:
    """Everything the ledger holds about ONE person, split at the instant they became a customer.

    Rows before the instant are what it cost to acquire them; rows at it or after it are what it
    costs to keep serving them. With no instant everything so far is acquisition, and
    ``acquisition_complete`` is ``False`` — a statement about the figure, not about the person."""

    tenant_id: str
    identity_id: str
    sessions: int                      # distinct, and a blank session is not one
    tokens_in: int
    tokens_out: int
    tokens: int
    cost_brl: float
    acquisition_cost_brl: float
    acquisition_tokens: int
    maintenance_cost_brl: float
    acquisition_complete: bool
    first_at: Optional[datetime]       # aware, UTC; None = no rows
    last_at: Optional[datetime]
    by_stage: "tuple[StageSpend, ...]"  # costliest first
    #: The distinct UTC days with a row, ascending.
    active_days: "tuple[date, ...]" = ()

    @property
    def has_rows(self) -> bool:
        """Whether the ledger holds any row for this person — one of zero tokens counts."""
        return self.first_at is not None


#: The cuts of a window. Each one is a column the ledger already has:
#:
#: * ``message`` — one turn: the rows that share ``(identity_id, session_id, created_at)``. Every
#:   row of a turn carries the turn's START, so they share one instant. A row with no session
#:   belongs to no message and is reported apart (``loose_*``);
#: * ``day`` / ``week`` / ``month`` — of ``created_at``, in the time zone asked for. The week is
#:   ISO-8601 (``YYYY-Www``): the first days of January can belong to the year before;
#: * ``session`` / ``persona`` / ``user`` / ``model`` — the column of that name;
#: * ``group`` — one line per shared room; ``group_member`` — one line per person, over the
#:   room rows only.
SPEND_GRANULARITIES: "tuple[str, ...]" = ("message", "day", "session", "persona", "user",
                                          "month", "week", "model", "group", "group_member")
#: The cuts that are a calendar interval: contiguous, and shown newest first.
TIME_GRANULARITIES: "frozenset[str]" = frozenset({"day", "week", "month"})
#: The cuts that count only the rows of shared rooms.
GROUP_GRANULARITIES: "frozenset[str]" = frozenset({"group", "group_member"})

_CALENDAR = {"day": "%Y-%m-%d", "week": "%G-W%V", "month": "%Y-%m"}


@dataclass(frozen=True)
class SpendGroup:
    """One line of a :class:`SpendBreakdown`."""

    #: The bucket: the day, week, month, session, persona, person, model or room. ``""`` for
    #: ``message``, whose key is ``(identity_id, session_id, at)``.
    key: str
    tokens: int
    cost_brl: float
    #: Rows, one per call to a model — not turns.
    calls: int
    at: float = 0.0
    identity_id: str = ""
    session_id: str = ""
    persona_id: str = ""
    #: ``by_model=True`` only: this line split by model, costliest first — the same rows grouped
    #: again, so the parts add up to the line.
    by_model: "tuple[SpendGroup, ...]" = ()
    #: ``group`` only: the distinct turns of the room. ``None`` = NOT COUNTED, which is not zero.
    turns: "Optional[int]" = None


@dataclass(frozen=True)
class SpendBreakdown:
    """A window of the ledger, cut.

    The totals are added up over the rows, apart from the groups, so what is not shown is
    ``total − shown − loose`` and can be checked. ``groups`` is cut at the limit asked for;
    ``group_count`` is how many there are."""

    granularity: str
    groups: "tuple[SpendGroup, ...]"
    group_count: int
    tokens: int
    cost_brl: float
    calls: int
    #: ``message`` only: the rows that belong to no message.
    loose_tokens: int = 0
    loose_cost_brl: float = 0.0
    loose_calls: int = 0


def spend_order_key(granularity: str) -> "Callable[[SpendGroup], tuple]":
    """THE order of a breakdown. Newest first for the cuts that are time; costliest first for the
    others, a tie broken by tokens and then by key, so two runs never disagree. A cost is compared
    at nine decimals: beyond them the difference is the order the rows were added in."""
    if granularity == "message":
        return lambda g: (-g.at, g.identity_id, g.session_id)
    if granularity in TIME_GRANULARITIES:
        # Two calendar buckets never overlap, so ordering by first instant orders the buckets.
        return lambda g: (-g.at, g.key)
    return lambda g: (-round(g.cost_brl, 9), -g.tokens, g.key)


def rooms_of(rules: LedgerRules) -> RoomRules:
    """``rules.rooms``, or a refusal. Without it a room's rows would be counted as a person's."""
    if rules.rooms is None:
        raise LedgerRefused("rooms_unknown", "rules.rooms")
    return rules.rooms


def check_granularity(granularity: Any) -> None:
    if not isinstance(granularity, str) or granularity not in SPEND_GRANULARITIES:
        raise LedgerRefused("unknown_granularity", "granularity")


def breakdown_events(events: "Sequence[Any]", granularity: str, *, rules: LedgerRules, limit: int,
                     tz_name: str = "UTC", by_model: bool = False) -> SpendBreakdown:
    """Cut ``events`` by ``granularity``. The rows are already ONE company's, one window's and, for
    the :data:`GROUP_GRANULARITIES`, already only rooms' rows: this looks at none of the three.

    ``tz_name`` decides which calendar day, week or month a row falls in (read by
    ``rules.zone_of``). ``by_model`` splits the lines shown by model; ``message`` ignores it."""
    check_granularity(granularity)
    tz = rules.zone_of(tz_name)
    checked = rules.unchecked is not True
    if checked and (isinstance(limit, bool) or not isinstance(limit, int)):
        raise LedgerRefused("not_whole", "limit")
    rooms = rooms_of(rules) if granularity == "group" else None
    buckets: "dict[tuple, list]" = {}
    # by_model: bucket key -> model -> [tokens, cost, calls], off the same rows as the line.
    model_buckets: "dict[str, dict[str, list]]" = {}
    turn_keys: "dict[tuple, set]" = {}
    loose: "list" = [0, 0.0, 0]
    all_tokens: "list" = []
    all_costs: "list[float]" = []
    for e in events:
        if checked:
            check_count(e.total_tokens, "total_tokens")
            check_number(e.created_at or 0.0, "created_at", most=MAX_INSTANT)
        else:
            check_summable(e.total_tokens, "total_tokens")
        cost = brl(e, rules)
        at = float(e.created_at or 0.0)
        all_tokens.append(e.total_tokens)
        all_costs.append(cost)
        if granularity == "message":
            if not e.session_id:
                loose[0] += e.total_tokens
                loose[1] += cost
                loose[2] += 1
                continue
            key: tuple = (e.identity_id, e.session_id, at)
        elif granularity in TIME_GRANULARITIES:
            key = (datetime.fromtimestamp(at, tz).strftime(_CALENDAR[granularity]),)
        elif granularity == "persona":
            key = (rules.stages.persona_key(e.persona_id, e.stage),)
        elif rooms is not None:
            key = (rooms.room_of(e.session_id) or "",)
        else:
            key = ({"session": e.session_id, "user": e.identity_id or "", "model": e.model,
                    "group_member": e.identity_id or ""}[granularity],)
        acc = buckets.setdefault(key, [0, 0.0, 0, "", at])
        acc[0] += e.total_tokens
        acc[1] += cost
        acc[2] += 1
        acc[3] = max(acc[3], e.persona_id or "")
        acc[4] = min(acc[4], at)
        if rooms is not None and rules.stages.is_turn(e.stage):
            turn_keys.setdefault(key, set()).add((e.identity_id or "", e.session_id, at))
        if by_model and granularity != "message":
            part = model_buckets.setdefault(key[0], {}).setdefault(e.model, [0, 0.0, 0])
            part[0] += e.total_tokens
            part[1] += cost
            part[2] += 1
    groups = []
    for key, (tokens, cost, count, persona, first) in buckets.items():
        if granularity == "message":
            groups.append(SpendGroup(key="", tokens=tokens, cost_brl=cost, calls=count,
                                     at=key[2], identity_id=key[0], session_id=key[1],
                                     persona_id=persona))
        else:
            groups.append(SpendGroup(key=key[0], tokens=tokens, cost_brl=cost, calls=count,
                                     at=first, turns=(len(turn_keys.get(key, ()))
                                                      if rooms is not None else None)))
    groups.sort(key=spend_order_key(granularity))
    shown = groups[:max(0, limit)]
    if by_model and granularity != "message":
        model_order = spend_order_key("model")
        shown = [replace(g, by_model=tuple(sorted(
            (SpendGroup(key=m, tokens=int(v[0]), cost_brl=float(v[1]), calls=int(v[2]))
             for m, v in model_buckets.get(g.key, {}).items()), key=model_order)))
                 for g in shown]
    return SpendBreakdown(
        granularity=granularity, groups=tuple(shown), group_count=len(groups),
        tokens=sum(all_tokens), cost_brl=sum(all_costs), calls=len(all_costs),
        loose_tokens=int(loose[0]), loose_cost_brl=float(loose[1]), loose_calls=int(loose[2]))
