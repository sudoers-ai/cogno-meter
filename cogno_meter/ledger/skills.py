"""
cogno_meter.ledger.skills — what each skill cost.

The rules of the split:

1. a turn costs the SUM of its rows;
2. it goes to the skill of the tools the turn used;
3. a turn that used several splits EVENLY between them, row by row;
4. a turn that used no tool is ``conversation``;
5. maintenance is kept apart, in ``memory``;
6. every row is counted once, so the lines add up to the total any other report shows for the same
   window.

The link between a row and its skill is a key written ON THE ROW (``UsageEvent.skills``) when the
turn is recorded. The report is then one pass over the rows every other report reads, and the last
rule holds without a second table to keep in step. A row with no key is ``unattributed``, never
guessed into a skill.

The even split makes ``tokens`` and ``cost_brl`` fractional, which is why they are floats.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from cogno_meter.ledger.checks import (
    MAX_INSTANT,
    check_company,
    check_count,
    check_instant,
    check_number,
    check_period,
    check_summable,
)
from cogno_meter.ledger.errors import LedgerRefused
from cogno_meter.ledger.events import brl
from cogno_meter.ledger.rules import LedgerRules

#: Joins the skills of a turn in one key. A unit separator: valid in a database's text, and not a
#: character a skill's name has.
SKILL_KEY_SEP = "\x1f"
#: The key of a turn that used no tool. Not the empty string: that one means NOT RECORDED.
SKILL_KEY_CONVERSATION = "\x1fconv"

BUCKET_CONVERSATION = "conversation"
BUCKET_MEMORY = "memory"
BUCKET_UNATTRIBUTED = "unattributed"
BUCKET_SYSTEM = "system"


def turn_skill_key(tool_names: "Iterable[str]", *, skill_of: "Callable[[str], str]") -> str:
    """The key for every row of a turn that used ``tool_names``: its skills, once each, sorted.

    ``skill_of`` says which skill a tool belongs to."""
    skills = sorted({skill_of(str(name)) for name in tool_names if str(name)})
    if not skills:
        return SKILL_KEY_CONVERSATION
    return SKILL_KEY_SEP.join(skills)


def skills_in_key(key: str) -> "tuple[str, ...]":
    """The skills a key names: none for a conversation, none for a row that was never stamped."""
    if not key or key == SKILL_KEY_CONVERSATION:
        return ()
    return tuple(s for s in key.split(SKILL_KEY_SEP) if s)


@dataclass(frozen=True)
class SkillSpend:
    """One line: a skill, or one of the buckets that are not a skill."""

    skill: str
    tokens: float
    cost_brl: float
    #: Distinct turns — ``(identity_id, session_id, created_at)`` — not rows.
    turns: int


@dataclass(frozen=True)
class SkillCostBreakdown:
    """A company's window, by skill.

    ``by_skill`` (costliest first) plus the four buckets add up to the total:

    * ``conversation`` — turns that used no tool;
    * ``memory`` — :attr:`StageRules.maintenance`;
    * ``unattributed`` — rows of a turn that carry no key;
    * ``system`` — what was spent outside any turn."""

    by_skill: "tuple[SkillSpend, ...]"
    conversation: SkillSpend
    memory: SkillSpend
    unattributed: SkillSpend
    system: SkillSpend
    total_tokens: int
    total_cost_brl: float


@dataclass
class _Line:
    tokens: float = 0.0
    cost_brl: float = 0.0
    turns: "set" = field(default_factory=set)

    def add(self, tokens: float, cost_brl: float, turn_key: Any) -> None:
        self.tokens += tokens
        self.cost_brl += cost_brl
        if turn_key is not None:
            self.turns.add(turn_key)

    def spend(self, label: str) -> SkillSpend:
        return SkillSpend(skill=label, tokens=self.tokens, cost_brl=self.cost_brl,
                          turns=len(self.turns))


def skill_cost_breakdown(events: "Iterable[Any]", *, tenant_id: str, rules: LedgerRules,
                         period: "Optional[str]" = None,
                         since: "Optional[float]" = None) -> SkillCostBreakdown:
    """Put every row of ``tenant_id`` in the window in exactly ONE line.

    Any object with the attributes of a :class:`UsageEvent` will do, so a store can hand over the
    few columns this reads."""
    checked = rules.unchecked is not True
    if checked:
        check_company(tenant_id)
        if period is not None:
            check_period(period)
        if since is not None:
            check_instant(since, "since")
    skills: "dict[str, _Line]" = {}
    conversation, memory, unattributed, system = _Line(), _Line(), _Line(), _Line()
    total_tokens = 0
    total_cost = 0.0
    for e in events:
        if e.tenant_id != tenant_id:
            continue
        if period is not None and e.period != period:
            continue
        if since is not None and (e.created_at or 0) < since:
            continue
        if checked:
            check_count(e.total_tokens, "total_tokens")
            check_number(e.created_at or 0.0, "created_at", most=MAX_INSTANT)
        else:
            check_summable(e.total_tokens, "total_tokens")
        tokens = int(e.total_tokens)
        cost = brl(e, rules)
        total_tokens += tokens
        total_cost += cost
        turn_key = (e.identity_id or "", e.session_id or "", float(e.created_at or 0.0))
        # Upkeep and system work with no session is nobody's turn.
        in_session = turn_key if e.session_id else None
        key = getattr(e, "skills", "") or ""
        named = skills_in_key(key)
        if (e.stage or "") in rules.stages.maintenance:
            memory.add(tokens, cost, in_session)
        elif named:
            for s in named:
                skills.setdefault(s, _Line()).add(tokens / len(named), cost / len(named), turn_key)
        elif key == SKILL_KEY_CONVERSATION:
            conversation.add(tokens, cost, turn_key)
        elif rules.stages.is_conversation(e.stage or ""):
            unattributed.add(tokens, cost, turn_key)
        else:
            system.add(tokens, cost, in_session)
    by_skill = tuple(sorted((line.spend(s) for s, line in skills.items()),
                            key=lambda x: (-x.cost_brl, -x.tokens, x.skill)))
    return SkillCostBreakdown(
        by_skill=by_skill,
        conversation=conversation.spend(BUCKET_CONVERSATION),
        memory=memory.spend(BUCKET_MEMORY),
        unattributed=unattributed.spend(BUCKET_UNATTRIBUTED),
        system=system.spend(BUCKET_SYSTEM),
        total_tokens=total_tokens, total_cost_brl=total_cost)


# ── offered against used: what a skill costs by being switched on ────────────────────────
# INFORMATIVE. None of it enters a SkillCostBreakdown, and none of it moves a total.

@dataclass(frozen=True)
class TurnTools:
    """The tools of one turn: offered, used, and how long each description was IF that was
    recorded."""

    offered: "Sequence[str]" = ()
    used: "Sequence[str]" = ()
    desc_chars: "Optional[Mapping[str, int]]" = None


@dataclass(frozen=True)
class ToolOfferStat:
    """In how many TURNS one tool was offered, and in how many it was used."""

    tool: str
    skill: str
    offered: int
    used: int
    #: The longest description seen. ``None`` = not recorded; 0 would say an empty one was sent.
    desc_chars: Optional[int]


@dataclass(frozen=True)
class SkillOfferStat:
    """:class:`ToolOfferStat` by skill. A turn counts ONCE for a skill, however many of its tools
    it offered."""

    skill: str
    offered: int
    used: int
    #: The mean of the longest description of each tool that recorded one. ``None`` = none did.
    desc_chars_avg: Optional[float]


def _length(value: Any) -> "Optional[int]":
    """A length that was really measured, or ``None``."""
    try:
        check_number(value, "tools_desc_chars", most=math.inf)
    except LedgerRefused:
        return None
    return int(value)


def _longest(turns: "Sequence[TurnTools]") -> "dict[str, int]":
    chars: "dict[str, int]" = {}
    for t in turns:
        for name, value in (t.desc_chars or {}).items():
            size = _length(value)
            if size is not None:
                chars[str(name)] = max(chars.get(str(name), 0), size)
    return chars


def _turns_per_name(turns: "Sequence[Sequence[str]]",
                    label: "Callable[[str], str]") -> "dict[str, int]":
    out: "dict[str, int]" = {}
    for listed in turns:
        for name in {label(str(n)) for n in (listed or []) if str(n)}:
            out[name] = out.get(name, 0) + 1
    return out


def tool_offer_stats(turns: "Sequence[TurnTools]", *,
                     skill_of: "Callable[[str], str]") -> "tuple[ToolOfferStat, ...]":
    """Offered and used, per tool. Most offered first, then most used, then by name."""
    offered = _turns_per_name([t.offered for t in turns], str)
    used = _turns_per_name([t.used for t in turns], str)
    chars = _longest(turns)
    stats = [ToolOfferStat(tool=n, skill=skill_of(n), offered=offered.get(n, 0),
                           used=used.get(n, 0), desc_chars=chars.get(n))
             for n in {*offered, *used, *chars}]
    return tuple(sorted(stats, key=lambda s: (-s.offered, -s.used, s.tool)))


def skill_offer_stats(turns: "Sequence[TurnTools]", *,
                      skill_of: "Callable[[str], str]") -> "tuple[SkillOfferStat, ...]":
    """Offered and used, per skill, counted from the turns and not from the tools' counts."""
    offered = _turns_per_name([t.offered for t in turns], skill_of)
    used = _turns_per_name([t.used for t in turns], skill_of)
    sizes: "dict[str, list[int]]" = {}
    for name, size in _longest(turns).items():
        sizes.setdefault(skill_of(name), []).append(size)
    stats = [SkillOfferStat(skill=s, offered=offered.get(s, 0), used=used.get(s, 0),
                            desc_chars_avg=(sum(sizes[s]) / len(sizes[s])) if s in sizes else None)
             for s in {*offered, *used, *sizes}]
    return tuple(sorted(stats, key=lambda s: (-s.offered, -s.used, s.skill)))


def turn_tools_from_trace(trace: "Optional[Mapping]", *, block: str) -> TurnTools:
    """Read one stored turn back: ``trace[block]`` with ``tools_offered`` (names), ``tools`` (rows
    with a ``tool``) and, when it was recorded, ``tools_desc_chars`` (name → length).

    What is not there stays empty or ``None``. A length that is no real count is not recorded."""
    found = trace.get(block) if isinstance(trace, Mapping) else None
    ego: "Mapping" = found if isinstance(found, Mapping) else {}
    offered = [str(n) for n in (ego.get("tools_offered") or []) if str(n)]
    used = [str(row.get("tool") or "")
            for row in (ego.get("tools") or []) if isinstance(row, Mapping)]
    raw = ego.get("tools_desc_chars")
    sizes: "Optional[dict[str, int]]" = None
    if isinstance(raw, Mapping):
        sizes = {}
        for name, value in raw.items():
            size = _length(value)
            if str(name) and size is not None:
                sizes[str(name)] = size
    return TurnTools(offered=offered, used=[n for n in used if n], desc_chars=sizes)
