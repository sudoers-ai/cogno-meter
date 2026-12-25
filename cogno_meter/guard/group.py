"""What each group room of a tenant cost: the ranking of a spending page.

A turn in a room is metered under its author AND under the room, so this ranking overlaps the one by
contact: the two never add up, and the answer says so (``overlaps_top_identities``).

Not measured is not zero. A ledger that cannot cut by room, a missing registry, a failed read or a
cost that is not a number answers ``measured: False`` with ``None`` figures; no rooms under
``measured: True`` is the measured "no room spent anything".
"""

from __future__ import annotations

import logging
from typing import Any

from cogno_meter.guard._numbers import UnreadableValue, read_amount, read_count

logger = logging.getLogger(__name__)


def _unmeasured(window_hours: float) -> dict:
    return {"measured": False, "window_hours": window_hours, "overlaps_top_identities": True,
            "total_cost_brl": None, "group_count": None, "groups": []}


def _cost(raw: Any) -> float:
    value = read_amount(raw, "cost")
    if value is None:
        raise UnreadableValue("cost")
    return value


async def top_group_spend(usage: Any, groups: Any, tenant_id: str, *, now: float, limit: int,
                          window_hours: float) -> dict:
    """The ``limit`` costliest rooms of a tenant over the ``window_hours`` before ``now`` (epoch
    seconds), costliest first.

    ``{measured, window_hours, overlaps_top_identities, total_cost_brl, group_count, groups}``; each
    group is ``{name, turns, total_tokens, cost_brl, share_pct}``. ``name`` is the REGISTERED name,
    or ``None``: never the room id, which is a chat address. ``share_pct`` is of everything the
    tenant spent in the window, ``None`` when that is zero.

    ``usage`` answers ``spend_breakdown(tenant_id, granularity="group", since, until, limit)`` and
    ``by_stage(tenant_id, since)``; ``groups`` answers ``list_groups(tenant_id)``. Bad arguments
    raise; a read that fails is answered as not measured."""
    hours, until = read_amount(window_hours, "window_hours"), read_amount(now, "now")
    if not hours or until is None or not read_count(limit, "limit"):
        raise ValueError("now, limit and window_hours are positive numbers")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required")
    if groups is None or not hasattr(usage, "spend_breakdown"):
        return _unmeasured(window_hours)
    since = now - window_hours * 3_600.0
    try:
        names = {str(g.group_id): str(g.name or "").strip()
                 for g in await groups.list_groups(tenant_id)}
        cut = await usage.spend_breakdown(tenant_id, granularity="group", since=since, until=now,
                                          limit=limit)
        # Read AFTER the cut, so a row landing between the two can only grow the whole.
        total = sum(_cost(s.provider_cost_brl) for s in await usage.by_stage(tenant_id, since=since))
        rows = [{"name": names.get(g.key) or None, "turns": g.turns, "total_tokens": g.tokens,
                 "cost_brl": _cost(g.cost_brl),
                 "share_pct": (g.cost_brl / total * 100.0) if total > 0 else None}
                for g in cut.groups]
        count = cut.group_count
    except Exception as exc:           # noqa: BLE001 - a spending page never breaks over a read
        logger.warning("event=billing_groups_read_failed error=%s", type(exc).__name__)
        return _unmeasured(window_hours)
    return {"measured": True, "window_hours": window_hours, "overlaps_top_identities": True,
            "total_cost_brl": total, "group_count": count, "groups": rows}


__all__ = ["top_group_spend"]
