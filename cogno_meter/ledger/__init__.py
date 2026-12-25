"""
cogno_meter.ledger — the book of what was used: which company, how much, at what price.

Import it by its path: ``import cogno_meter.ledger``.
"""

from cogno_meter.ledger.breakdown import (
    GROUP_GRANULARITIES,
    SPEND_GRANULARITIES,
    TIME_GRANULARITIES,
    IdentitySpend,
    SpendBreakdown,
    SpendGroup,
    StageSpend,
    StageUsage,
    breakdown_events,
    spend_order_key,
)
from cogno_meter.ledger.errors import REFUSALS, LedgerRefused, LedgerWriteError
from cogno_meter.ledger.events import (
    MESSAGE_MODALITY,
    PAID_CALL_MODALITY,
    MeteredTurn,
    StageCall,
    UsageEvent,
    absorbed_by_platform,
    brl,
    check_event,
    events_by_stage,
    events_from_context,
    price_event,
    usage_from_context,
)
from cogno_meter.ledger.periods import current_period, previous_period
from cogno_meter.ledger.rules import (
    STAGE_KEY_CONVERSATION,
    STAGE_KEY_PREFIX,
    LedgerRules,
    RoomRules,
    StageRules,
    strict_zone,
)

__all__ = [
    # what it reads by
    "LedgerRules", "StageRules", "RoomRules", "strict_zone", "STAGE_KEY_PREFIX",
    "STAGE_KEY_CONVERSATION",
    # what it says no with
    "LedgerRefused", "LedgerWriteError", "REFUSALS",
    # rows
    "UsageEvent", "MeteredTurn", "StageCall", "PAID_CALL_MODALITY", "MESSAGE_MODALITY",
    "usage_from_context", "events_by_stage", "events_from_context", "price_event", "check_event",
    "absorbed_by_platform", "brl", "current_period", "previous_period",
    # reports
    "SPEND_GRANULARITIES", "TIME_GRANULARITIES", "GROUP_GRANULARITIES", "StageUsage", "StageSpend",
    "IdentitySpend", "SpendGroup", "SpendBreakdown", "breakdown_events", "spend_order_key",
]
