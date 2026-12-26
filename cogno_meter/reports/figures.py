"""
cogno_meter.reports.figures — an amount read from a ledger, and an amount written in a report.

What is read has to be a real amount: a figure that is missing, NaN, infinite or negative raises, and
the report then says that it was not measured. Reading it as zero would report spend as free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cogno_meter._numbers import usable_number

#: ``R$ 1234.5678`` and ``1,234``.
NUMBERS_EN = "en"
#: Brazilian marks and two decimals, ``R$ 1.234,57`` and ``1.234``. An amount above zero and below one
#: cent is written with four decimals, so what was spent never reads ``R$ 0,00``.
NUMBERS_PT_BR = "pt_br"
#: Brazilian marks and always four decimals, ``R$ 1.234,5678``.
NUMBERS_PT_BR_EXACT = "pt_br_exact"
NUMBER_STYLES: "tuple[str, ...]" = (NUMBERS_EN, NUMBERS_PT_BR, NUMBERS_PT_BR_EXACT)

_SWAP_MARKS = str.maketrans({",": ".", ".": ","})


def check_style(numbers: str) -> str:
    if numbers not in NUMBER_STYLES:
        raise ValueError(f"numbers must be one of {', '.join(map(repr, NUMBER_STYLES))}")
    return numbers


def money(value: float, numbers: str = NUMBERS_EN) -> str:
    """An amount in BRL. The rounding is here and nowhere else, so whoever copies the figure copies it
    whole."""
    if check_style(numbers) == NUMBERS_EN:
        return f"R$ {value:.4f}"
    places = 2 if numbers == NUMBERS_PT_BR and not 0 < abs(value) < 0.01 else 4
    return f"R$ {value:,.{places}f}".translate(_SWAP_MARKS)


def count(value: Any, numbers: str = NUMBERS_EN) -> str:
    """A number of tokens or of calls, with its thousands apart."""
    text = f"{value:,}"
    return text if check_style(numbers) == NUMBERS_EN else text.translate(_SWAP_MARKS)


def dust_free(value: float) -> float:
    """What is left after a subtraction, without the last bits that would print ``-0.0000``. A real
    negative stays: it is a defect, and it has to be seen."""
    return 0.0 if abs(value) < 1e-9 else value


@dataclass(frozen=True)
class Spent:
    """Tokens, BRL and calls: the three figures of every line."""

    tokens: Any
    cost_brl: float
    calls: Any


def spent(row: Any) -> Spent:
    """The figures of one line of a breakdown, each of them a real amount."""
    return Spent(usable_number(row.tokens, "tokens"), usable_number(row.cost_brl, "cost_brl"),
                 usable_number(row.calls, "calls"))
