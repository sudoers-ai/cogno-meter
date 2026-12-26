"""
cogno_meter.reports — what was spent, told to whoever may know it.

* :mod:`~cogno_meter.reports.costs`: :class:`CostReports`, the cost of a company and of each person in it,
  by day, conversation, person, room, model or persona, as text and as figures.
* :mod:`~cogno_meter.reports.ask`: one call of a language model's cost tool, turned into one report.
* :mod:`~cogno_meter.reports.words`: which cut and which window a message names.
* :mod:`~cogno_meter.reports.windows`: the stretch a figure was added up over, and its name.
* :mod:`~cogno_meter.reports.access`: whose figures a role may see.
* :mod:`~cogno_meter.reports.trail`: :class:`TrailReports`, the audit trail of a company, and
  :mod:`~cogno_meter.reports.redact`, the masking of secrets.

Three rules hold in all of them. A report is about ONE company. What a role may not see is refused, and so
is everything the role check does not say clearly. A read that failed is "not measured", never zero.

No database is touched here: the stores and the directories are handed in. See ``docs/REPORTS.md``.
"""

from cogno_meter.reports.access import Reach, ReachOf, reach_of_roles, read_reach
from cogno_meter.reports.answers import MEASURED, REFUSED, UNREAD, ReportAnswer
from cogno_meter.reports.ask import (
    ERROR,
    OK,
    OUTPUT_FORMATS,
    PER_PERSON_COST_PRIVATE,
    AskPolicy,
    CostQuestion,
    ToolAnswer,
    answer_cost_question,
)
from cogno_meter.reports.costs import (
    COST_READ_FAILED,
    MAX_OFFERED_PEOPLE,
    MAX_OWN_ROOMS,
    CostReports,
    PeopleDirectory,
    RoomDirectory,
    SpendReads,
    rolling_24h_label,
)
from cogno_meter.reports.cuts import (
    DEFAULT_GRANULARITY,
    DEFAULT_MESSAGE_LINES,
    MAX_COST_LINES,
    MODEL_SPLIT_CUTS,
    SERIES_BY,
    UNIT_NAMES,
    LineNames,
    ReportLabels,
)
from cogno_meter.reports.figures import (
    NUMBER_STYLES,
    NUMBERS_EN,
    NUMBERS_PT_BR,
    NUMBERS_PT_BR_EXACT,
    count,
    money,
)
from cogno_meter.reports.names import (
    ASK,
    LEFT_OUT,
    NONE,
    SURE,
    Found,
    NameSearchFailed,
    SearchName,
    find_by_name,
)
from cogno_meter.reports.redact import redact_secrets
from cogno_meter.reports.trail import (
    TRAIL_READ_FAILED,
    AuditTrail,
    ClosedView,
    OpenView,
    TrailReports,
    matches_action,
    matches_action_or_whole_id,
)
from cogno_meter.reports.windows import (
    COST_WINDOWS,
    DEFAULT_COST_WINDOW,
    MAX_WINDOW_DAYS,
    WINDOW_NAMES,
    CostWindow,
    bucket_bounds,
    calendar_buckets,
    period_cutoff,
    period_label,
    resolve_cost_window,
    resolve_explicit_window,
    whole_history_note,
    with_empty_buckets,
)
from cogno_meter.reports.words import (
    CUT_OF_DIMENSION,
    DISTRIBUTION_FRAMES,
    DISTRIBUTION_NOUNS,
    GRANULARITY_LEXICON,
    WINDOW_LEXICON,
    as_cut,
    as_window,
    cuts_after_a_frame,
    folded_words,
    granularity_from_text,
    is_person_cost_cut,
    window_from_text,
)

__all__ = [
    # the cost
    "CostReports", "ReportAnswer", "MEASURED", "REFUSED", "UNREAD", "SpendReads", "PeopleDirectory",
    "RoomDirectory", "ReportLabels", "LineNames", "rolling_24h_label", "COST_READ_FAILED",
    "DEFAULT_GRANULARITY", "DEFAULT_MESSAGE_LINES", "MAX_COST_LINES", "MODEL_SPLIT_CUTS", "SERIES_BY",
    "UNIT_NAMES",
    # who may see it
    "Reach", "ReachOf", "reach_of_roles", "read_reach", "MAX_OWN_ROOMS",
    # a name somebody typed
    "SearchName", "SURE", "ASK", "LEFT_OUT", "NONE", "Found", "NameSearchFailed", "find_by_name",
    "MAX_OFFERED_PEOPLE",
    # one call of a tool
    "answer_cost_question", "CostQuestion", "ToolAnswer", "AskPolicy", "OK", "ERROR", "OUTPUT_FORMATS",
    "PER_PERSON_COST_PRIVATE", "is_person_cost_cut",
    # words
    "GRANULARITY_LEXICON", "WINDOW_LEXICON", "DISTRIBUTION_FRAMES", "DISTRIBUTION_NOUNS",
    "CUT_OF_DIMENSION", "folded_words", "cuts_after_a_frame", "granularity_from_text",
    "window_from_text", "as_cut", "as_window",
    # windows
    "COST_WINDOWS", "DEFAULT_COST_WINDOW", "MAX_WINDOW_DAYS", "WINDOW_NAMES", "CostWindow",
    "resolve_cost_window", "resolve_explicit_window", "period_label", "period_cutoff",
    "whole_history_note", "calendar_buckets", "bucket_bounds", "with_empty_buckets",
    # figures
    "NUMBERS_EN", "NUMBERS_PT_BR", "NUMBERS_PT_BR_EXACT", "NUMBER_STYLES", "money", "count",
    # the audit trail
    "TrailReports", "AuditTrail", "ClosedView", "OpenView", "matches_action",
    "matches_action_or_whole_id", "redact_secrets", "TRAIL_READ_FAILED",
]
