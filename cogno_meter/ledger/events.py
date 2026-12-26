"""
cogno_meter.ledger.events — one call to a model, as a row with a price.

A turn hands over its stage metrics; this turns them into :class:`UsageEvent` rows, prices each
one ONCE, and knows how to file a row the platform pays for. Nothing here writes anything.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Protocol, Sequence

from cogno_meter.ledger.checks import (
    MAX_AMOUNT,
    MAX_INSTANT,
    MAX_RATE,
    check_company,
    check_count,
    check_number,
    check_period,
    check_summable,
    check_text,
)
from cogno_meter.ledger.errors import LedgerRefused
from cogno_meter.ledger.rules import LedgerRules
from cogno_meter.pricing import PriceBook
from cogno_meter.types import Modality, UsageRecord

#: A call with a price of its own (a paid search): it has no tokens, so the producer puts the cost
#: on the row and pricing keeps it.
PAID_CALL_MODALITY = "tool_call"
#: A message that left without a turn: counted, and never priced.
MESSAGE_MODALITY = "message"


class StageCall(Protocol):
    """What one stage of a turn spent. ``cached_tokens`` is read when it is there."""

    stage: Any
    model: Any
    tokens_in: Any
    tokens_out: Any
    embedding_tokens: Any


class MeteredTurn(Protocol):
    """A finished turn: anything with the list of its stage calls."""

    @property
    def stage_metrics(self) -> "Sequence[Any]": ...


@dataclass
class UsageEvent:
    """One row of the fine ledger — a single call's spend.

    Built POSITIONALLY by callers, so a new field goes at the END: one inserted in the middle
    silently turns a cost into a count."""

    tenant_id: str
    period: str
    stage: str
    model: str
    modality: str              # a Modality value, PAID_CALL_MODALITY or MESSAGE_MODALITY
    tokens_in: int
    tokens_out: int
    total_tokens: int          # what draws down the allowance
    provider_cost_usd: float = 0.0
    identity_id: str = ""      # who it was for; "" = nobody in particular
    session_id: str = ""
    created_at: float = 0.0    # epoch seconds; 0 = the store stamps the time of the insert
    # Audio only, and not stored: the price book charges speech by the minute and by the character,
    # while the row keeps the billable figure. They ride on the event so it can be priced.
    chars: int = 0
    audio_minutes: float = 0.0
    # The rate of the day the usage happened, stamped when the row is written. Every converted
    # figure is ``provider_cost_usd × this``, so history does not move when the rate does.
    # 0 = not stamped: LedgerRules.unstamped_rate converts it.
    fx_usd_brl: float = 0.0
    # A hand-over inside the turn. It splits a report's line in two and touches no amount.
    is_lean: bool = False
    # The SUBSET of ``tokens_in`` the provider served from its own cache: never an extra amount, and
    # not part of ``total_tokens``. It lowers the cost and nothing else. Stored because it is only
    # ever in the provider's answer: a row written without it can never be priced again.
    cached_tokens: int = 0
    # The turn died before it finished. The tokens were spent all the same; a credit decision has
    # to tell the two apart.
    turn_failed: bool = False
    # Who executed the turn. "" = not recorded.
    persona_id: str = ""
    # Whose credential the provider charged: "tenant", "platform", or None = NOT MEASURED. It names
    # the key, not who pays: a call on the company's key can still be the platform's expense.
    key_origin: Optional[str] = None
    # Which skills the turn used, as one key (cogno_meter.ledger.skills). "" = not recorded.
    skills: str = ""
    # Names this piece of usage, once inside its company. A ledger counts an id ONE time, however
    # often it is written. It names work that was DONE: a message that is executed again spends again,
    # and that is another id.
    usage_id: str = ""


def check_amounts(event: Any) -> None:
    """Refuse a row that could spoil a sum."""
    for column in ("tokens_in", "tokens_out", "total_tokens", "cached_tokens", "chars"):
        check_count(getattr(event, column), column)
    check_number(event.provider_cost_usd, "provider_cost_usd", most=MAX_AMOUNT)
    check_number(event.audio_minutes, "audio_minutes", most=MAX_AMOUNT)
    check_number(event.fx_usd_brl, "fx_usd_brl", most=MAX_RATE)
    if event.created_at is not None:             # None and 0 both mean "stamp it"
        check_number(event.created_at, "created_at", most=MAX_INSTANT)


def check_summed(event: Any) -> None:
    """The columns a sum is made of, by the rule even an unchecked ledger keeps."""
    for column in ("tokens_in", "tokens_out", "total_tokens", "provider_cost_usd"):
        check_summable(getattr(event, column), column)
    if event.fx_usd_brl is not None:
        check_summable(event.fx_usd_brl, "fx_usd_brl")


def check_event(event: Any) -> None:
    """:func:`check_amounts`, and a row that belongs to no company, to no period, or whose stage or
    model is not text."""
    check_company(event.tenant_id)
    check_period(event.period)
    check_text(event.stage, "stage")
    check_text(event.model, "model")
    check_amounts(event)


def _check_call(call: Any, rules: LedgerRules) -> None:
    """Refuse a stage's metrics when what they say was spent is not a count, or names no model a
    price could be looked up by. An unchecked ledger still refuses an amount that is none."""
    if rules.unchecked is True:
        for column in ("tokens_in", "tokens_out", "embedding_tokens"):
            if getattr(call, column) is not None:
                check_summable(getattr(call, column), column)
        return
    check_text(call.model or "", "model")
    counted = [(column, getattr(call, column))
               for column in ("tokens_in", "tokens_out", "embedding_tokens")]
    for column, value in counted:
        if value is not None:
            check_count(value, column)
    if call.tokens_in or call.tokens_out:        # half a measurement is not one
        for column, value in counted[:2]:
            if value is None:
                raise LedgerRefused("not_a_number", column)
    cached = getattr(call, "cached_tokens", 0)
    if cached and (isinstance(cached, bool) or not isinstance(cached, int)):
        raise LedgerRefused("not_whole", "cached_tokens")


def brl(event: Any, rules: LedgerRules) -> float:
    """One row's cost in BRL, at the rate it was stamped with — THE conversion, for every reader.

    A row with no rate converts at ``rules.unstamped_rate``. A row whose cost or rate is not a real
    amount is refused: the sum it would enter is somebody's money."""
    checked = rules.unchecked is not True
    check_number(event.provider_cost_usd, "provider_cost_usd", most=MAX_AMOUNT if checked else math.inf)
    if event.fx_usd_brl is not None:
        check_number(event.fx_usd_brl, "fx_usd_brl", most=MAX_RATE if checked else math.inf)
    return event.provider_cost_usd * (event.fx_usd_brl or rules.unstamped_rate)


def _cached(call: Any) -> int:
    """The prompt tokens the provider served from its cache. 0 = none, or nobody said; the price
    book then charges the full rate, so not knowing never makes a call cheaper."""
    return max(0, int(getattr(call, "cached_tokens", 0) or 0))


def _priced(rec: UsageRecord, book: PriceBook, rules: LedgerRules) -> float:
    """What the book asks for one call. A book checks its rates when it is built, and holds them in a
    plain dict: one that was spoiled later refuses the row instead of pricing it."""
    cost = book.usage_cost_usd(rec)
    check_number(cost, "provider_cost_usd", most=math.inf if rules.unchecked is True else MAX_AMOUNT)
    return cost


def usage_from_context(ctx: MeteredTurn, *, embedding_model: str,
                       rules: LedgerRules) -> "list[UsageRecord]":
    """A finished turn's metrics as ``UsageRecord``\\ s — the shape the price book reads.

    Each stage gives one record for its model and one for its embedder, when it used them. The
    embedder's name is not in the metrics, so it is asked for."""
    records: "list[UsageRecord]" = []
    for m in ctx.stage_metrics:
        _check_call(m, rules)
        if m.tokens_in or m.tokens_out:
            records.append(UsageRecord(Modality.LLM, m.model or "unknown",
                                       tokens_in=m.tokens_in, tokens_out=m.tokens_out,
                                       cached_tokens=_cached(m)))
        if m.embedding_tokens:
            records.append(UsageRecord(Modality.EMBEDDING, embedding_model,
                                       tokens_in=m.embedding_tokens))
    return records


def events_by_stage(ctx: MeteredTurn, *, tenant_id: str, period: str, book: PriceBook,
                    embedding_model: str, rules: LedgerRules, identity_id: str = "",
                    session_id: str = "", is_lean: bool = False) -> "list[list[UsageEvent]]":
    """The rows of a turn, ONE LIST PER ``ctx.stage_metrics`` ENTRY, in that order.

    Aligned with the metrics so that whoever annotates a stage with its cost takes it from the row
    that was written, and never prices the call again: a second pricing is a second answer the day
    a rate changes."""
    return rows_of_calls(ctx.stage_metrics, tenant_id=tenant_id, period=period, book=book,
                         embedding_model=embedding_model, rules=rules, identity_id=identity_id,
                         session_id=session_id, is_lean=is_lean)


def rows_of_calls(calls: "Iterable[Any]", *, tenant_id: str, period: str, book: PriceBook,
                  embedding_model: str, rules: LedgerRules, identity_id: str, session_id: str,
                  is_lean: bool) -> "list[list[UsageEvent]]":
    """:func:`events_by_stage` over the calls themselves."""
    by_stage: "list[list[UsageEvent]]" = []
    for m in calls:
        _check_call(m, rules)
        events: "list[UsageEvent]" = []
        stage = m.stage or "unknown"
        if m.tokens_in or m.tokens_out:
            cached = _cached(m)
            rec = UsageRecord(Modality.LLM, m.model or "unknown", tokens_in=m.tokens_in,
                              tokens_out=m.tokens_out, cached_tokens=cached)
            events.append(UsageEvent(
                tenant_id=tenant_id, period=period, stage=stage, model=rec.model,
                modality="llm", tokens_in=m.tokens_in, tokens_out=m.tokens_out,
                cached_tokens=cached, total_tokens=m.tokens_in + m.tokens_out,
                provider_cost_usd=_priced(rec, book, rules), identity_id=identity_id,
                session_id=session_id, is_lean=is_lean))
        if m.embedding_tokens:
            rec = UsageRecord(Modality.EMBEDDING, embedding_model, tokens_in=m.embedding_tokens)
            events.append(UsageEvent(
                tenant_id=tenant_id, period=period, stage=stage, model=embedding_model,
                modality="embedding", tokens_in=m.embedding_tokens, tokens_out=0,
                total_tokens=m.embedding_tokens, provider_cost_usd=_priced(rec, book, rules),
                identity_id=identity_id, session_id=session_id, is_lean=is_lean))
        by_stage.append(events)
    return by_stage


def events_from_context(ctx: MeteredTurn, *, tenant_id: str, period: str, book: PriceBook,
                        embedding_model: str, rules: LedgerRules, identity_id: str = "",
                        session_id: str = "", is_lean: bool = False) -> "list[UsageEvent]":
    """:func:`events_by_stage`, flattened."""
    return [e for rows in events_by_stage(
        ctx, tenant_id=tenant_id, period=period, book=book, embedding_model=embedding_model,
        rules=rules, identity_id=identity_id, session_id=session_id, is_lean=is_lean)
        for e in rows]


def price_event(event: UsageEvent, book: PriceBook, rules: LedgerRules) -> float:
    """The provider's cost (USD) of one row — THE pricing point for what is spent outside a turn.

    One place, so a new producer cannot forget to price what it spent. A modality nobody described
    is refused rather than priced at zero: zero is a claim about money, and it hides the call from
    the ceiling and from the bill. ``rules.free_modalities`` names the ones that really are free."""
    if rules.unchecked is not True:
        check_amounts(event)
    else:
        for column in ("tokens_in", "tokens_out", "total_tokens", "chars", "audio_minutes"):
            if getattr(event, column) is not None:
                check_summable(getattr(event, column), column)
    modality = event.modality.lower() if isinstance(event.modality, str) else ""
    if modality == "llm":
        rec = UsageRecord(Modality.LLM, event.model, tokens_in=event.tokens_in,
                          tokens_out=event.tokens_out, cached_tokens=_cached(event))
    elif modality == "embedding":
        rec = UsageRecord(Modality.EMBEDDING, event.model, tokens_in=event.tokens_in)
    elif modality in ("stt", "tts"):
        rec = UsageRecord(Modality.STT if modality == "stt" else Modality.TTS, event.model,
                          chars=event.chars, minutes=event.audio_minutes)
    elif modality == PAID_CALL_MODALITY:
        # The book meters tokens and this has none: the producer's price is the price.
        # Only an unchecked ledger gets here with none, or with one below zero: neither costs anything.
        price = event.provider_cost_usd or 0.0
        try:
            check_summable(price, "provider_cost_usd")
        except LedgerRefused as refused:
            if refused.code != "negative":
                raise
            return 0.0
        return float(price)
    elif (modality == MESSAGE_MODALITY or modality in rules.free_modalities
            or rules.unknown_modality_is_free is True):
        return 0.0
    else:
        raise LedgerRefused("unknown_modality", "modality")
    return _priced(rec, book, rules)


def absorbed_by_platform(events: "Iterable[UsageEvent]", *,
                         platform_tenant: str) -> "list[UsageEvent]":
    """File rows the PLATFORM pays for: each one moves to ``platform_tenant``, and the company it
    was spent for goes to its identity column, so the number stays attributable and leaves that
    company's reports, ceiling and bill.

    In place, and returned. A row that is already the platform's is left alone, so filing twice
    changes nothing. Write them with :meth:`Meter.record_unbilled_events`: no allowance moves."""
    check_company(platform_tenant, "platform_tenant")
    out = list(events)
    for e in out:
        if e.tenant_id != platform_tenant:
            e.identity_id, e.tenant_id = e.tenant_id, platform_tenant
    return out
