"""
cogno_meter.reports.access — whose figures a role may see.

The library knows no role. The caller hands in the check, and only one of the two answers below, given
by that check, opens anything: no check, an unknown role, an error or any other answer is a refusal.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Collection, Optional

from cogno_meter.ledger.checks import names


class Reach(Enum):
    """How far a role sees."""

    #: Every person of the company, one by one, and the company as a whole.
    EVERYONE = "everyone"
    #: What the person asking spent, and nothing else.
    OWN = "own"
    NOTHING = "nothing"


#: ``reach_of(role)`` answers :attr:`Reach.EVERYONE` or :attr:`Reach.OWN`; anything else refuses.
ReachOf = Callable[[str], Any]


def reach_of_roles(*, everyone: "Collection[str]", own: "Collection[str]" = ()) -> ReachOf:
    """A check over two closed sets of role names, compared letter by letter. A role in both is a mistake
    in the sets, and a blank one would open the reports to a caller with no role: neither builds."""
    wide, narrow = names(everyone, "everyone"), names(own, "own")
    if wide & narrow or any(not role.strip() for role in wide | narrow):
        raise ValueError("a role belongs to one of the two sets, and has a name")

    def reach_of(role: str) -> Reach:
        if role in wide:
            return Reach.EVERYONE
        return Reach.OWN if role in narrow else Reach.NOTHING

    return reach_of


def read_reach(reach_of: "Optional[ReachOf]", role: Any) -> Reach:
    """What ``reach_of`` answers for ``role``, or :attr:`Reach.NOTHING`. Never raises."""
    if reach_of is None or not isinstance(role, str):
        return Reach.NOTHING
    try:
        answer = reach_of(role)
    except Exception:                                      # noqa: BLE001 — a check that failed opens nothing
        return Reach.NOTHING
    return answer if isinstance(answer, Reach) else Reach.NOTHING


def is_allowed(check: "Optional[Callable[[str], Any]]", role: Any) -> bool:
    """Whether ``check`` answers the literal ``True`` for ``role``. Never raises."""
    if check is None or not isinstance(role, str):
        return False
    try:
        return check(role) is True
    except Exception:                                      # noqa: BLE001 — a check that failed opens nothing
        return False
