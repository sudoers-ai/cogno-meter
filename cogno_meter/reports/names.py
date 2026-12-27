"""
cogno_meter.reports.names — a person or a room, found by name.

How near two names may be is the caller's rule, handed in as ``search_name``. Without it only the exact
name counts and nothing is suggested. An id is compared exactly, and a name never overrides one. Only the
sentence that leaves a room out does, and only a search reads it: without one no room is ever left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Tuple

from cogno_meter.reports._text import fold

SURE = "sure"
ASK = "ask"
NONE = "none"
#: Every room that fits is one the person asked to leave out. It comes before :data:`ASK`, because a sentence
#: that leaves a name out leaves out all the rooms that have it, and :data:`NONE` never stands for it.
LEFT_OUT = "left_out"

#: ``search_name(query, [(id, label), ...], said=..., near=...)``. The answer is read by attribute:
#: ``outcome`` is one of the four above, ``chosen`` has the ``id`` of a sure one and of one that is left out,
#: ``options`` the ones to ask about, and never one that is left out.
#:
#: ``near`` is ``False`` when who asks may see only their own figures. Then only a whole registered name, or
#: an id, is :data:`SURE`: a first name that finds somebody says that nobody else has it.
SearchName = Callable[..., Any]
Entry = Tuple[str, str]


class NameSearchFailed(Exception):
    """The search raised, its answer names nobody on the list, or it does not find a room by the name that room
    is registered with. That is not "nobody by that name".

    ``error_class`` is the class of what went wrong: its text may repeat a name."""

    def __init__(self, error_class: str) -> None:
        super().__init__("the name could not be looked up")
        self.error_class = error_class


@dataclass(frozen=True)
class Found:
    outcome: str
    #: Of the sure one, or of the room that was left out.
    id: str = field(default="", repr=False)
    #: The registered name of each entry to ask about. Two entries can share one.
    options: "tuple[str, ...]" = field(default=(), repr=False)


def _words(name: str) -> "list[str]":
    folded = fold(name)
    return re.findall(r"\w+", folded) or folded.split()


def same_name(one: str, other: str) -> bool:
    """Whether two names are one, but for the accents, the case, the spaces and the punctuation."""
    return _words(one) == _words(other)


def _read(answer: Any, known: "dict[str, str]", rooms: bool) -> Found:
    if answer.outcome == NONE:
        return Found(NONE)
    if answer.outcome == SURE and answer.chosen.id in known:
        return Found(SURE, id=answer.chosen.id)
    if answer.outcome == LEFT_OUT and rooms and answer.chosen.id in known:
        return Found(LEFT_OUT, id=answer.chosen.id)
    if answer.outcome == ASK:
        ids = dict.fromkeys(option.id for option in answer.options)
        options = tuple(known[i] for i in ids if i in known)
        if options:
            return Found(ASK, options=options)
    raise ValueError


def find_by_name(query: str, entries: "Iterable[Entry]", search_name: "Optional[SearchName]" = None,
                 *, said: str = "", near: bool = False, rooms: bool = False) -> Found:
    """The one of ``entries`` that ``query`` names. An entry with a blank id is not one of them: it would be
    found, and then narrow the report to nobody, which reads as everybody.

    ``said`` is what the person wrote, for a search that reads it, and ``near`` how far it may go
    (:data:`SearchName`). ``rooms`` says that the entries are rooms, and a sentence can leave one of them out.
    Its id does not find it then: the search is asked once about its registered name, with no other room of
    that name on the list, because the id already says which one it is. :data:`LEFT_OUT` is the answer that
    counts there. A search that does not find that room by its own name has left it out and did not say so: it
    is one that failed. A person is never left out. Raises :class:`NameSearchFailed`."""
    known: "dict[str, str]" = {}
    for entry_id, label in entries:
        if entry_id.strip():
            known.setdefault(entry_id, label)

    def ask(search: SearchName, name: str, among: "dict[str, str]") -> Found:
        try:
            return _read(search(name, list(among.items()), said=said, near=near), among, rooms)
        except Exception as exc:                           # noqa: BLE001 — logged by its class
            raise NameSearchFailed(type(exc).__name__) from None

    wanted = query.strip()
    if not wanted:
        return Found(NONE)
    if wanted in known:
        if search_name is not None and rooms and said.strip() and known[wanted].strip():
            name = known[wanted]
            found = ask(search_name, name, {entry_id: label for entry_id, label in known.items()
                                            if entry_id == wanted or not same_name(label, name)})
            if found.outcome == LEFT_OUT:
                return found
            if found.id != wanted and name not in found.options:
                raise NameSearchFailed(ValueError.__name__)
        return Found(SURE, id=wanted)
    if search_name is not None:
        return ask(search_name, wanted, known)
    same = [entry_id for entry_id, label in known.items() if label == wanted]
    if len(same) == 1:
        return Found(SURE, id=same[0])
    return Found(ASK, options=(wanted,) * len(same)) if same else Found(NONE)
