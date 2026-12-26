"""
cogno_meter.reports.names — a person or a room, found by name.

How near two names may be is the caller's rule, handed in as ``search_name``. Without it only the exact
name counts and nothing is suggested. An id is compared exactly, and a name never overrides one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Tuple

SURE = "sure"
ASK = "ask"
NONE = "none"

#: ``search_name(query, [(id, label), ...], said="")``. The answer is read by attribute: ``outcome`` is
#: one of the three above, ``chosen`` has the ``id`` of a sure one, ``options`` the ones to ask about.
SearchName = Callable[..., Any]
Entry = Tuple[str, str]


class NameSearchFailed(Exception):
    """The search raised, or its answer names nobody on the list. That is not "nobody by that name".

    ``error_class`` is the class of what went wrong: its text may repeat a name."""

    def __init__(self, error_class: str) -> None:
        super().__init__("the name could not be looked up")
        self.error_class = error_class


@dataclass(frozen=True)
class Found:
    outcome: str
    id: str = field(default="", repr=False)
    #: The registered name of each entry to ask about. Two entries can share one.
    options: "tuple[str, ...]" = field(default=(), repr=False)


def _read(answer: Any, known: "dict[str, str]") -> Found:
    if answer.outcome == NONE:
        return Found(NONE)
    if answer.outcome == SURE and answer.chosen.id in known:
        return Found(SURE, id=answer.chosen.id)
    if answer.outcome == ASK:
        ids = dict.fromkeys(option.id for option in answer.options)
        options = tuple(known[i] for i in ids if i in known)
        if options:
            return Found(ASK, options=options)
    raise ValueError


def find_by_name(query: str, entries: "Iterable[Entry]", search_name: "Optional[SearchName]" = None,
                 *, said: str = "") -> Found:
    """The one of ``entries`` that ``query`` names. An entry with a blank id is left out: it would be
    found, and then narrow the report to nobody, which reads as everybody.

    ``said`` is what the person wrote, for a search that reads it. Raises :class:`NameSearchFailed`."""
    known: "dict[str, str]" = {}
    for entry_id, label in entries:
        if entry_id.strip():
            known.setdefault(entry_id, label)
    wanted = query.strip()
    if not wanted:
        return Found(NONE)
    if wanted in known:
        return Found(SURE, id=wanted)
    if search_name is not None:
        try:
            return _read(search_name(wanted, list(known.items()), said=said), known)
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            raise NameSearchFailed(type(exc).__name__) from None
    same = [entry_id for entry_id, label in known.items() if label == wanted]
    if len(same) == 1:
        return Found(SURE, id=same[0])
    return Found(ASK, options=(wanted,) * len(same)) if same else Found(NONE)
