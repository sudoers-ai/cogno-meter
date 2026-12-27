"""
cogno_meter.reports.words — which cut and which window a message asks for, in the person's own words.

The tables are language data in Portuguese, Spanish and English, written folded (no accents, no case).
They are a net under a model that already filled the arguments: a message that names exactly ONE cut
decides it, because those words are the evidence and the argument is a reading of them. None named, or
two, and the argument stands.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from cogno_meter.ledger.breakdown import SPEND_GRANULARITIES
from cogno_meter.reports._text import fold, text_of

#: The phrases that name a cut. Those of the two room cuts are long on purpose: "the sales group asked for
#: it" has the word "group" in it and names no cut.
GRANULARITY_LEXICON: "dict[str, tuple[str, ...]]" = {
    "message": ("por mensagem", "cada mensagem", "por mensaje", "cada mensaje",
                "per message", "each message", "by message"),
    "day": ("por dia", "diario", "diaria", "per day", "by day", "daily"),
    "session": ("por sessao", "por sesion", "por conversa", "por conversacion",
                "per session", "by session", "per conversation", "by conversation"),
    "persona": ("por persona", "per persona", "by persona"),
    "user": ("por usuario", "por usuaria", "per user", "by user"),
    "month": ("por mes", "mensal", "mensalmente", "mensual", "per month", "by month",
              "monthly"),
    "week": ("por semana", "semanal", "semanalmente", "per week", "by week", "weekly"),
    "model": ("por modelo", "cada modelo", "per model", "by model"),
    "group": ("por grupo", "por sala", "per group", "by group", "por grupos"),
    "group_member": ("quem mais gastou no grupo", "por pessoa no grupo", "por membro do grupo",
                     "who spent the most in the group", "per person in the group"),
}
#: The phrases that name a window. "hj" is how "hoje" is typed on a phone.
WINDOW_LEXICON: "dict[str, tuple[str, ...]]" = {
    "today": ("hoje", "hj", "hoy", "today"),
    "yesterday": ("ontem", "ayer", "yesterday"),
    "this_week": ("esta semana", "essa semana", "nesta semana", "desta semana",
                  "this week"),
    "this_month": ("este mes", "esse mes", "neste mes", "deste mes", "this month"),
}
#: A cut is also named right after one of these: "distributed by persona", "split across the days".
DISTRIBUTION_FRAMES: "tuple[str, ...]" = (
    "distribuido", "distribuida", "distribuidos", "distribuidas", "distribuicao",
    "dividido", "dividida", "divididos", "divididas", "divisao",
    "detalhado", "detalhada", "detalhados", "detalhadas", "detalhamento",
    "desglosado", "desglosados", "desglose",                                  # es
    "distributed", "split", "broken down", "breakdown",                        # en
)
#: The noun of each cut, as it follows a frame.
DISTRIBUTION_NOUNS: "dict[str, tuple[str, ...]]" = {
    "message": ("mensagem", "mensagens", "mensaje", "mensajes", "message", "messages"),
    "day": ("dia", "dias", "day", "days"),
    "session": ("sessao", "sessoes", "conversa", "conversas", "sesion", "sesiones",
                "conversacion", "conversaciones", "session", "sessions", "conversation",
                "conversations"),
    "persona": ("persona", "personas"),
    "user": ("usuario", "usuarios", "usuaria", "usuarias", "user", "users"),
    "month": ("mes", "meses", "month", "months"),
    "week": ("semana", "semanas", "week", "weeks"),
    "model": ("modelo", "modelos", "model", "models"),
    "group": ("grupo", "grupos", "sala", "salas", "group", "groups"),
}
_CUT_OF_NOUN = {noun: cut for cut, nouns in DISTRIBUTION_NOUNS.items() for noun in nouns}
_DISTRIBUTION_RE = re.compile(
    rf" (?:{'|'.join(DISTRIBUTION_FRAMES)}) (?:por|pelo|pela|pelos|pelas|entre|by|per|across) "
    r"(?:(?:o|a|os|as|cada|el|la|los|las|each|the) )?(?P<noun>[a-z]+) ")

#: The cuts that show what ONE person spent, and the reports that are about one. A conversation counts as
#: one person's: its id is often made of their address.
PERSON_CUTS: "frozenset[str]" = frozenset({"user", "group_member", "message", "session"})
PROFILE_DIMENSIONS: "frozenset[str]" = frozenset({"profile", "acquisition"})
PERSON_DIMENSIONS: "frozenset[str]" = frozenset({"user", "contact"})
#: The report by pipeline stage, which is not a cut either.
STAGE_DIMENSIONS: "frozenset[str]" = frozenset({"stage", "layer"})
#: The dimensions that name no cut and are understood: the default one.
DEFAULT_DIMENSIONS: "frozenset[str]" = frozenset({"summary", "total", "budget"})
#: The dimensions that name a cut, read as that cut.
CUT_OF_DIMENSION: "dict[str, str]" = {
    "persona": "persona", "turn": "message", "message": "message", "user": "user",
    "contact": "user", "day": "day", "month": "month", "session": "session", "week": "week",
    "model": "model"}


def folded_words(said: str) -> str:
    """The words of ``said``, folded, one space apart and one at each end, so that a phrase between two
    spaces is a phrase of whole words."""
    return " " + re.sub(r"[^0-9a-z]+", " ", fold(said)) + " "


def cuts_after_a_frame(said: str) -> "set[str]":
    """The cuts named right after one of :data:`DISTRIBUTION_FRAMES`."""
    return {_CUT_OF_NOUN[m.group("noun")] for m in _DISTRIBUTION_RE.finditer(folded_words(said))
            if m.group("noun") in _CUT_OF_NOUN}


def _named(said: str, table: "Mapping[str, tuple[str, ...]]") -> "set[str]":
    text = folded_words(said)
    return {name for name, phrases in table.items() if any(f" {p} " in text for p in phrases)}


def _only(found: "set[str]") -> "Optional[str]":
    return next(iter(found)) if len(found) == 1 else None


def granularity_from_text(said: str) -> "Optional[str]":
    """The one cut ``said`` names, by a phrase or after a frame; ``None`` for none, or for two."""
    return _only(_named(said, GRANULARITY_LEXICON) | cuts_after_a_frame(said))


def window_from_text(said: str) -> "Optional[str]":
    """The one window ``said`` names; ``None`` for none, or for two."""
    return _only(_named(said, WINDOW_LEXICON))


def as_cut(asked: str) -> str:
    """A ``granularity`` argument written another way ("messages", "per_message") as the cut it is. What is
    not recognised comes back as it was, for the report to say which cuts exist."""
    if asked.rstrip("s") in SPEND_GRANULARITIES:
        return asked.rstrip("s")
    return granularity_from_text(asked.replace("_", " ")) or asked


def as_window(period: str) -> str:
    """A ``period`` argument written another way ("this month") as the window it is, or as it was."""
    name = re.sub(r"[\s\-]+", "_", period)
    if re.fullmatch(r"last_\d{1,3}_days", name):
        return name
    return window_from_text(period.replace("_", " ")) or period


def effective_cut(*, granularity: Any = "", dimension: Any = "", said: str = "") -> str:
    """The cut a request runs: the one its words name, else its ``granularity``, else the one its
    ``dimension`` names, else ``""``."""
    return (granularity_from_text(said) or as_cut(text_of(granularity).lower())
            or CUT_OF_DIMENSION.get(text_of(dimension).lower(), ""))


def is_person_cost_cut(*, granularity: Any = "", by: Any = "", user_id: Any = "", person: Any = "",
                       dimension: Any = "", said: str = "") -> bool:
    """Whether a request shows what ONE person spent. The one definition of it, for whoever answers in a
    room that other people read."""
    asked = text_of(dimension).lower()
    return bool(effective_cut(granularity=granularity, dimension=dimension, said=said) in PERSON_CUTS
                or text_of(by).lower() in ("user", "group_member")
                or text_of(user_id) or text_of(person)
                or asked in PROFILE_DIMENSIONS | PERSON_DIMENSIONS)
