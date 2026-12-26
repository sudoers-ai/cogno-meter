"""
cogno_meter.ledger — the book of what was used: which company, how much, at what price.

The rest of the library is arithmetic over usage somebody else kept. This is the keeping: a call
becomes a priced row (:mod:`~cogno_meter.ledger.events`), the :class:`Meter` writes it for the
company it was given, and the readers cut it by day, by person, by model, by skill
(:mod:`~cogno_meter.ledger.breakdown`, :mod:`~cogno_meter.ledger.skills`,
:mod:`~cogno_meter.ledger.profile`).

No database is touched here. :class:`UsageStore` and :class:`UsageEventStore` are what a durable
adapter implements; the in-memory ones are for development and tests.

Import it by its path: ``from cogno_meter.ledger import Meter``.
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
from cogno_meter.ledger.meter import (
    ExtraEvents,
    LedgerWrite,
    Meter,
    RecordUsage,
    TurnFacts,
    TurnUsage,
    UsageRecorder,
    record_outbound,
    require_recorder,
)
from cogno_meter.ledger.periods import current_period, previous_period
from cogno_meter.ledger.profile import (
    ACQUISITION_DATED,
    ACQUISITION_UNDATED,
    VALID_ACQUISITION_STATUS,
    AcquisitionCost,
    FinancialProfile,
    RelationshipCost,
    TotalCost,
    acquisition_status,
    build_financial_profile,
    days_engaged,
    is_excluded_identity,
    parse_onboarded_at,
)
from cogno_meter.ledger.rules import (
    STAGE_KEY_CONVERSATION,
    STAGE_KEY_PREFIX,
    LedgerRules,
    RoomRules,
    StageRules,
    strict_zone,
)
from cogno_meter.ledger.skills import (
    BUCKET_CONVERSATION,
    BUCKET_MEMORY,
    BUCKET_SYSTEM,
    BUCKET_UNATTRIBUTED,
    SKILL_KEY_CONVERSATION,
    SKILL_KEY_SEP,
    SkillCostBreakdown,
    SkillOfferStat,
    SkillSpend,
    ToolOfferStat,
    TurnTools,
    skill_cost_breakdown,
    skill_offer_stats,
    skills_in_key,
    tool_offer_stats,
    turn_skill_key,
    turn_tools_from_trace,
)
from cogno_meter.ledger.stores import (
    InMemoryUsageEventStore,
    InMemoryUsageStore,
    UsageEntry,
    UsageEventStore,
    UsageStore,
    aware,
    like_prefix_pattern,
    maintenance_exclusion_sql,
)

__all__ = [
    # the door
    "Meter", "LedgerWrite", "TurnUsage", "TurnFacts", "ExtraEvents", "UsageRecorder",
    "RecordUsage", "require_recorder", "record_outbound",
    # what it reads by
    "LedgerRules", "StageRules", "RoomRules", "strict_zone", "STAGE_KEY_PREFIX",
    "STAGE_KEY_CONVERSATION",
    # what it says no with
    "LedgerRefused", "LedgerWriteError", "REFUSALS",
    # rows
    "UsageEvent", "MeteredTurn", "StageCall", "PAID_CALL_MODALITY", "MESSAGE_MODALITY",
    "usage_from_context", "events_by_stage", "events_from_context", "price_event", "check_event",
    "absorbed_by_platform", "brl", "current_period", "previous_period",
    # stores
    "UsageStore", "UsageEntry", "UsageEventStore", "InMemoryUsageStore", "InMemoryUsageEventStore",
    "maintenance_exclusion_sql", "like_prefix_pattern", "aware",
    # reports
    "SPEND_GRANULARITIES", "TIME_GRANULARITIES", "GROUP_GRANULARITIES", "StageUsage", "StageSpend",
    "IdentitySpend", "SpendGroup", "SpendBreakdown", "breakdown_events", "spend_order_key",
    # skills
    "SKILL_KEY_SEP", "SKILL_KEY_CONVERSATION", "BUCKET_CONVERSATION", "BUCKET_MEMORY",
    "BUCKET_UNATTRIBUTED", "BUCKET_SYSTEM", "turn_skill_key", "skills_in_key", "SkillSpend",
    "SkillCostBreakdown", "skill_cost_breakdown", "TurnTools", "ToolOfferStat", "SkillOfferStat",
    "tool_offer_stats", "skill_offer_stats", "turn_tools_from_trace",
    # one customer
    "ACQUISITION_DATED", "ACQUISITION_UNDATED", "VALID_ACQUISITION_STATUS", "AcquisitionCost",
    "RelationshipCost", "TotalCost", "FinancialProfile", "acquisition_status",
    "build_financial_profile", "days_engaged", "is_excluded_identity", "parse_onboarded_at",
]
