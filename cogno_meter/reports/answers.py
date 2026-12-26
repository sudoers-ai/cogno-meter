"""
cogno_meter.reports.answers — what a report comes back as.

A sentence alone cannot be told apart from another sentence, so every answer carries its status: a
report that was refused or could not be read is never mistaken for one that measured nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

#: The figures were read. Nothing spent, under this status, is a measured zero.
MEASURED = "measured"
#: The question was not answered: who asked may not see it, or it asks for something that is not there.
REFUSED = "refused"
#: A read failed. Nothing is known about what was spent.
UNREAD = "unread"


@dataclass(frozen=True)
class ReportAnswer:
    """``text`` is the report, or the sentence that says why there is none.

    ``data`` holds the figures of the granular report. It is ``None``, never zeros, when they were not
    measured, and for the reports that are text only."""

    status: str
    text: str = field(repr=False)
    data: "Optional[dict[str, Any]]" = field(default=None, repr=False)

    @property
    def measured(self) -> bool:
        return self.status == MEASURED


def measured(text: str, data: "Optional[dict[str, Any]]" = None) -> ReportAnswer:
    return ReportAnswer(MEASURED, text, data)


def refused(text: str) -> ReportAnswer:
    return ReportAnswer(REFUSED, text)


def unread(text: str) -> ReportAnswer:
    return ReportAnswer(UNREAD, text)
