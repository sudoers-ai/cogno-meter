"""Small readers of what a person or a model typed, shared by the modules of this package."""

from __future__ import annotations

import unicodedata
from typing import Any, Optional

#: The longest piece of somebody's own words a sentence repeats back.
MAX_ECHO = 60
#: The longest registered name, model or persona a line prints.
MAX_NAME = 120

_BREAKS = frozenset({"Cc", "Zl", "Zp"})


def one_line(value: Any, most: int = MAX_NAME) -> str:
    """``value`` on one line and no longer than ``most``. A line break inside a registered name would
    otherwise write a line of the report that nobody measured."""
    text = str(value)
    cut = text[:most]
    flat = "".join(" " if unicodedata.category(ch) in _BREAKS else ch for ch in cut)
    return flat + "…" if len(text) > most else flat


def echo(value: Any) -> str:
    """What was typed, as a sentence repeats it back."""
    return one_line(value, MAX_ECHO)


def text_of(value: Any) -> str:
    """What was typed, trimmed. ``None`` and every other empty value are blank."""
    return str(value).strip() if value else ""


def whole(value: Any) -> Optional[int]:
    """``value`` as a whole number, or ``None`` when it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


# The same fold as `cogno_homeo.vocabulary.text.fold`.
def fold(text: "Optional[str]") -> str:
    """Without accents and without case, so that a word is found however it was typed."""
    apart = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in apart if not unicodedata.combining(ch)).casefold()
