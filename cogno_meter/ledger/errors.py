"""
cogno_meter.ledger.errors — what the ledger says when it will not do something.

Two exceptions, and neither ever repeats a value: a company's id, a model's output or a database
driver's message in an exception text ends up in a log nobody planned for it. A refusal carries a
CODE from a closed list and the name of the field; a failed write carries the CLASS of the error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cogno_meter.ledger.events import UsageEvent

#: Every reason the ledger refuses for, and the sentence it is raised with.
REFUSALS: "dict[str, str]" = {
    "not_a_number": "it is not a number",
    "not_whole": "it is not a whole number",
    "not_finite": "it is NaN or infinite",
    "negative": "it is below zero",
    "not_positive": "it has to be above zero",
    "too_large": "it is larger than any real value of this field",
    "not_a_switch": "it has to be True or False, literally",
    "not_text": "it is not text",
    "not_a_collection": "it has to be a collection of names, not one name",
    "company_missing": "a company is required",
    "other_company": "the row belongs to a company other than the one it is being written for",
    "identity_missing": "it is blank; leave it out (None) to mean everybody",
    "prefix_missing": "it is blank, and a blank prefix matches every row",
    "period_missing": "a period is required",
    "other_period": "the row belongs to a period other than the one being written",
    "naive_time": "it has no time zone",
    "unknown_time_zone": "it is not a time zone this system knows",
    "unknown_granularity": "it is not one of SPEND_GRANULARITIES",
    "unknown_modality": "nothing says what a call of this modality costs",
    "rooms_unknown": "this cut needs LedgerRules.rooms",
    "model_missing": "a model name is required: a blank one is priced at zero",
    "usage_id_missing": "it is required: without one, usage reported twice is counted twice",
    "usage_id_reused": "it was already given to usage of another amount",
    "counts_blindly": "it has no add_once, so it cannot tell usage it already counted",
    "no_plan": "a hard limit needs a way to read the plan",
}


class LedgerRefused(ValueError):
    """The ledger will not take this value. Nothing was written.

    ``code`` is a key of :data:`REFUSALS`; ``field`` is the name of the argument or column. The
    value itself is on neither, nor in the message."""

    def __init__(self, code: str, field: str) -> None:
        super().__init__(f"{field}: {REFUSALS[code]}")
        self.code = code
        self.field = field


class LedgerWriteError(RuntimeError):
    """A store failed while a write was under way — and what the two ledgers hold now.

    The period totals and the fine rows are two stores with no transaction across them, so a
    failure can leave one ahead of the other. Whoever catches this has to know which:

    * ``failed`` — ``"totals"`` or ``"rows"``: the write that raised;
    * ``repeatable`` — the whole call may be made again, with the same usage ids, and as often as it
      takes: what a ledger already holds is not counted again. ``False`` when the store REFUSED the
      usage, and will again, or when the meter takes usage with no id: repeating a call can then count
      it twice, whatever the rest says;
    * ``totals_written`` — the ``(company, period)`` totals that HAD advanced before it. Empty means
      neither ledger is KNOWN to hold this usage;
    * ``rows`` — the fine rows that were not written, priced and stamped, so that they can be kept
      and written later (:meth:`Meter.record_unbilled_events` when the totals already count them).
      They name people: they are not in the message, and do not belong in a log;
    * ``rows_missing`` — how many they are;
    * ``error_class`` — the class of the store's own error. Its text is not here.

    Whether the write that raised was undone is not something this can know: a store that commits and
    then loses the connection raises too. That is what the ids are for."""

    def __init__(self, *, failed: str, totals_written: "tuple[tuple[str, str], ...]",
                 rows: "tuple[UsageEvent, ...]", error_class: str, repeatable: bool) -> None:
        super().__init__(
            f"the {failed} write failed ({error_class}): {len(totals_written)} period total(s) had "
            f"already advanced and {len(rows)} fine row(s) were not written")
        self.failed = failed
        self.totals_written = totals_written
        self.rows = rows
        self.rows_missing = len(rows)
        self.error_class = error_class
        self.repeatable = repeatable

    @property
    def nothing_written(self) -> bool:
        """No ledger is known to hold any of it."""
        return not self.totals_written
