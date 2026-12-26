"""
cogno_meter.ledger.profile — one customer's financial profile: what it cost to acquire them, and
what it costs to keep serving them.

Pure. The store has already done the arithmetic (``identity_spend_summary``); this reads the
instant that splits it and shapes the answer.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Collection, Mapping, Optional

from cogno_meter.ledger.breakdown import IdentitySpend, StageSpend
from cogno_meter.ledger.checks import MAX_TOTAL_AMOUNT, check_number, check_switch, names

logger = logging.getLogger("cogno_meter.ledger.profile")

#: Figures are sums of fractions of a cent: six decimals keeps them, and spares the reader
#: ``0.30000000000000004``.
_MONEY_DECIMALS = 6

#: The instant is known: what it cost to acquire them is a closed figure.
ACQUISITION_DATED = "dated"
#: It is not: the figures are EVERYTHING SO FAR. True of somebody still arriving and of somebody
#: who arrived before anybody wrote the date down, and it does not choose between them.
ACQUISITION_UNDATED = "undated"
VALID_ACQUISITION_STATUS: "tuple[str, ...]" = (ACQUISITION_DATED, ACQUISITION_UNDATED)


def is_excluded_identity(identity_id: str, excludes: "Collection[str]") -> bool:
    """Is this id a bucket of the ledger rather than a customer?

    ``excludes`` holds exact ids, or a prefix ending in ``*``. Give it the SAME list the profile
    shows, so the note and the rule are one. A blank id is not excluded: there is nobody there to
    exclude, and a prefix that matched it would match everybody."""
    ident = (identity_id or "").strip()
    if not ident:
        return False
    for pattern in names(excludes, "excludes"):
        if ident == pattern or (pattern.endswith("*") and ident.startswith(pattern[:-1])):
            return True
    return False


def acquisition_status(onboarded_at: "Optional[datetime]") -> str:
    """:data:`ACQUISITION_DATED` or :data:`ACQUISITION_UNDATED`. "In progress" is not one of them:
    a missing date does not say that anything is still going on."""
    return ACQUISITION_DATED if onboarded_at is not None else ACQUISITION_UNDATED


def parse_onboarded_at(extra: "Optional[Mapping[str, Any]]", *, key: str, identity_id: str = "",
                       digest: "Optional[Callable[[str], str]]" = None) -> "Optional[datetime]":
    """The instant stored under ``key``, aware and in UTC; ``None`` when it is absent or unreadable.

    An unreadable one is logged and read as absent: the profile then says it is undated, which is
    true, instead of hiding the figures that are known. ``digest`` turns the id into what the log
    line may carry; without it the line names nobody."""
    raw = (extra or {}).get(key)
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        # Inside the try: the first instant of the calendar, east of Greenwich, reads well and
        # then overflows on its way to UTC.
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        logger.warning("event=entry_date_unreadable identity=%s",
                       digest(identity_id) if digest is not None else "-")
        return None


def days_engaged(first_at: "Optional[datetime]", last_at: "Optional[datetime]") -> int:
    """UTC calendar days from the first row to the last, both included; 0 with no rows."""
    if first_at is None or last_at is None:
        return 0
    first = first_at.astimezone(timezone.utc).date()
    last = last_at.astimezone(timezone.utc).date()
    return max(0, (last - first).days) + 1


@dataclass(frozen=True)
class AcquisitionCost:
    cost_brl: float
    tokens: int
    complete: bool
    #: The same fact as ``complete``, from a closed vocabulary (:data:`VALID_ACQUISITION_STATUS`).
    status: str
    onboarded_at: Optional[str] = None
    first_interaction_at: Optional[str] = None


@dataclass(frozen=True)
class RelationshipCost:
    maintenance_cost_brl: float
    sessions: int
    days_engaged: int
    #: The TOTAL cost over every session; 0.0 with none.
    avg_cost_per_session_brl: float
    last_interaction_at: Optional[str] = None


@dataclass(frozen=True)
class TotalCost:
    cost_brl: float
    tokens_in: int
    tokens_out: int
    tokens: int


@dataclass(frozen=True)
class FinancialProfile:
    """The profile. ``registered`` says whether the customers' directory holds this person: the
    ledger outlives a deleted one, and its figures are as real as anybody's."""

    identity_id: str
    registered: bool
    acquisition: AcquisitionCost
    relationship: RelationshipCost
    total: TotalCost
    by_stage: "tuple[StageSpend, ...]"
    #: What is never part of a profile, said on every one of them.
    excludes: "tuple[str, ...]"

    def as_dict(self) -> "dict[str, Any]":
        """Plain dictionaries and lists, in the order of the fields."""
        out = asdict(self)
        out["by_stage"] = list(out["by_stage"])
        out["excludes"] = list(out["excludes"])
        return out


def _iso(moment: "Optional[datetime]") -> "Optional[str]":
    return None if moment is None else moment.astimezone(timezone.utc).isoformat()


def _rounded(value: float) -> float:
    return round(float(value), _MONEY_DECIMALS)


def build_financial_profile(spend: IdentitySpend, *, onboarded_at: "Optional[datetime]",
                            registered: bool, excludes: "Collection[str]",
                            unchecked: bool = False) -> FinancialProfile:
    """Shape a summary. ``onboarded_at`` is the SAME value the store split it on, passed through and
    not read again, so the date shown and the figures cannot disagree.

    A cost that is no real amount is refused. ``unchecked=True`` shapes it as it is — unsafe: a NaN
    is then shown, or sent, as a figure."""
    names(excludes, "excludes")
    check_switch(unchecked, "unchecked")

    def _money(value: float, field: str) -> float:
        if not unchecked:
            check_number(value, field, most=MAX_TOTAL_AMOUNT)
        return _rounded(value)

    sessions = spend.sessions
    return FinancialProfile(
        identity_id=spend.identity_id, registered=registered,
        acquisition=AcquisitionCost(
            cost_brl=_money(spend.acquisition_cost_brl, "acquisition_cost_brl"),
            tokens=spend.acquisition_tokens, complete=spend.acquisition_complete,
            status=acquisition_status(onboarded_at), onboarded_at=_iso(onboarded_at),
            first_interaction_at=_iso(spend.first_at)),
        relationship=RelationshipCost(
            maintenance_cost_brl=_money(spend.maintenance_cost_brl, "maintenance_cost_brl"),
            sessions=sessions, days_engaged=days_engaged(spend.first_at, spend.last_at),
            avg_cost_per_session_brl=(_money(spend.cost_brl / sessions, "cost_brl")
                                      if sessions else 0.0),
            last_interaction_at=_iso(spend.last_at)),
        total=TotalCost(cost_brl=_money(spend.cost_brl, "cost_brl"), tokens_in=spend.tokens_in,
                        tokens_out=spend.tokens_out, tokens=spend.tokens),
        by_stage=tuple(StageSpend(stage=s.stage, tokens=s.tokens,
                                  cost_brl=_money(s.cost_brl, "cost_brl"))
                       for s in spend.by_stage),
        excludes=tuple(excludes))
