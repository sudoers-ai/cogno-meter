"""
cogno_meter.ledger.rules — what the ledger has to be told before it can add anything up.

The ledger does not know the names of a product's stages, how its sessions are written, or what a
dollar was worth before anybody recorded it. :class:`LedgerRules` carries those answers, once, and
every part of the ledger reads the same object: two screens that convert the same row at two rates
is the defect this exists to make impossible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timezone, tzinfo
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from cogno_meter.ledger.checks import MAX_RATE, check_positive, check_switch, names
from cogno_meter.ledger.errors import LedgerRefused

#: Opens the key of a persona bucket that stands for a STAGE. A unit separator: valid in a
#: database's text, and never the start of a persona's id. A store that groups in SQL has to build
#: the same bytes.
STAGE_KEY_PREFIX = "\x1f"
#: The bucket of the conversation rows that carry no persona.
STAGE_KEY_CONVERSATION = STAGE_KEY_PREFIX + "conv"


@dataclass(frozen=True)
class StageRules:
    """What each stage name in the ledger is. The names are the caller's; none is assumed.

    A stage that is in no set is still counted and still shown, under its own name: an unknown
    stage hides nothing."""

    #: Upkeep nobody is waiting for. LEFT OUT of the daily ceiling (a sweep must not use up the day
    #: of the people being served) and nowhere else: the bill and every report still carry it.
    #: Left empty, everything counts towards the ceiling.
    maintenance: "frozenset[str]" = frozenset()
    #: Work done outside anybody's turn.
    system: "frozenset[str]" = frozenset()
    #: A step of a turn, by its exact name...
    conversation: "frozenset[str]" = frozenset()
    #: ...or by how the name starts. ``system`` is asked first where the two could both answer.
    conversation_prefixes: "tuple[str, ...]" = ()

    def __post_init__(self) -> None:
        for attr in ("maintenance", "system", "conversation"):
            object.__setattr__(self, attr, names(getattr(self, attr), attr))
        prefixes = names(self.conversation_prefixes, "conversation_prefixes")
        if "" in prefixes:
            raise LedgerRefused("prefix_missing", "conversation_prefixes")
        object.__setattr__(self, "conversation_prefixes", tuple(sorted(prefixes)))

    def is_conversation(self, stage: str) -> bool:
        """A step of a turn, by name or by prefix."""
        s = stage or ""
        return s in self.conversation or s.startswith(self.conversation_prefixes)

    def is_turn(self, stage: str) -> bool:
        """A step of a turn that is not listed as system work."""
        return (stage or "") not in self.system and self.is_conversation(stage)

    def persona_key(self, persona_id: str, stage: str) -> str:
        """The bucket a row joins when spend is cut by persona.

        A persona is itself. A row with none opens by STAGE, so a line of cost always says whose it
        is: a step of a turn joins :data:`STAGE_KEY_CONVERSATION`, anything else is keyed by its
        own stage name."""
        if persona_id:
            return persona_id
        if self.is_turn(stage):
            return STAGE_KEY_CONVERSATION
        return STAGE_KEY_PREFIX + (stage or "")


@dataclass(frozen=True)
class RoomRules:
    """How a session id says it belongs to a shared room rather than to a one-to-one conversation.

    ``is_room_line(session_id, tenant_id)`` — is this a room's session, of this company?
    ``room_of(session_id)`` — which room, or ``None``."""

    is_room_line: Callable[[str, str], bool]
    room_of: Callable[[str], Optional[str]]


def strict_zone(name: str) -> tzinfo:
    """The time zone called ``name``, or a refusal. A misspelt zone that quietly became another one
    would file the evening's spend under the wrong day."""
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:                                      # noqa: BLE001 — every failure is one answer
        pass
    raise LedgerRefused("unknown_time_zone", "tz_name")


@dataclass(frozen=True)
class LedgerRules:
    """Everything the ledger reads by. Give the same object to the stores and to the meter."""

    #: What converts a row that carries no rate of its own (USD → BRL). Required: the figures it
    #: produces look like every other one, so whoever runs this chooses it.
    unstamped_rate: float
    stages: StageRules = field(default_factory=StageRules)
    #: Needed only by the cuts that tell a room from a one-to-one conversation; they refuse
    #: without it.
    rooms: Optional[RoomRules] = None
    #: Reads a time zone's name.
    zone_of: Callable[[str], tzinfo] = strict_zone
    #: Modalities that cost nothing BY DECISION: a row that counts something and buys nothing.
    free_modalities: "frozenset[str]" = frozenset()
    #: ``True`` prices a modality nobody listed at zero instead of refusing it. Unsafe: a new kind of
    #: paid call is then recorded as free, and no ceiling and no bill ever sees it.
    unknown_modality_is_free: bool = False
    #: ``True`` takes every company, period and window as it is given, and an amount of any size.
    #: Unsafe: a blank company is written and read like a real one, and an instant in milliseconds is
    #: a row no window finds. An amount that is no amount (NaN, infinite, below zero, not a number) is
    #: refused all the same: one of them spoils every total it enters. So is a ceiling's window that
    #: names no company, which would add up everybody's.
    unchecked: bool = False

    def __post_init__(self) -> None:
        check_positive(self.unstamped_rate, "unstamped_rate", most=MAX_RATE)
        check_switch(self.unknown_modality_is_free, "unknown_modality_is_free")
        check_switch(self.unchecked, "unchecked")
        free = names(self.free_modalities, "free_modalities")
        object.__setattr__(self, "free_modalities", frozenset(m.lower() for m in free))
