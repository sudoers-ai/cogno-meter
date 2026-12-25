"""
cogno_meter.fx — USD→BRL as of the day the usage happened, not as of the day someone reads it.

Provider cost is denominated in USD (the price books are) and shown in BRL. Converting at READ
time silently **restates history**: last month's spend changes every time the rate moves, so no
figure a customer was ever shown can be reproduced. The rate is meant to be resolved once per UTC
day and **stamped on the usage row at write time**; reads just multiply. That is ordinary
transaction accounting, and it leaves exactly one conversion point.

Resolution order — every step falls forward, none raises:

1. in-process cache (the hot path: one dict hit)
2. the persisted daily table (:class:`FxRateStore`; survives a restart, shared by every worker)
3. **BCB PTAX** — the Brazilian central bank's official closing rate, free and keyless. The
   authority for BRL accounting, and the number an auditor would check against.
4. the most recent rate ever stored (a weekend, a holiday, or an outage)
5. the caller's fixed fallback

Nothing here may fail a request: a currency lookup that blocks metering would trade a rounding
error for lost usage data. And nothing that is not a rate is ever used as one: a zero, a negative
number, NaN or infinity is refused at every step, because each of them multiplies into a cost that
looks like a figure.

Step 3 needs ``httpx`` (``pip install "cogno-meter[fx]"``), imported only when it runs.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol, runtime_checkable

# An exception is logged by its CLASS only: its text is written by somebody else (a remote server,
# a database driver) and may carry an address. See LOGGING.md.
logger = logging.getLogger("cogno_meter.fx")

# BCB PTAX: closing USD quote for one date. It answers an EMPTY list on weekends and holidays —
# absence is the normal case, not an error, so the fetcher walks back to the last business day.
_PTAX_URL = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
             "CotacaoDolarDia(dataCotacao=@dataCotacao)"
             "?@dataCotacao='{mmddyyyy}'&$top=1&$format=json")
_PTAX_MAX_LOOKBACK_DAYS = 7

#: The sources (:meth:`DailyFxRates.resolve`) that mean "the day's rate is known for real". Any
#: other one is an estimate, or a rate the operator pinned — on every read, not just the first.
LIVE_SOURCES = frozenset({"store", "bcb-ptax", "cache"})


def today_utc() -> str:
    """The UTC day key (``YYYY-MM-DD``) rates are stored under."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def usable_rate(value: Any) -> Optional[float]:
    """``value`` as a rate, or ``None`` when it cannot be one: not a number, zero, negative, NaN or
    infinite."""
    try:
        rate = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


@runtime_checkable
class FxRateStore(Protocol):
    """Daily-rate persistence. The durable adapter is the caller's."""

    async def get(self, day: str) -> Optional[float]: ...
    async def put(self, day: str, rate: float, *, source: str = "") -> None: ...
    async def latest(self) -> Optional[float]: ...


class InMemoryFxRateStore:
    """A dict-backed :class:`FxRateStore`, for development and tests."""

    def __init__(self) -> None:
        self._by_day: dict[str, float] = {}

    async def get(self, day: str) -> Optional[float]:
        return self._by_day.get(day)

    async def put(self, day: str, rate: float, *, source: str = "") -> None:
        self._by_day[day] = rate

    async def latest(self) -> Optional[float]:
        return self._by_day[max(self._by_day)] if self._by_day else None


async def fetch_ptax(day: str, *, timeout_s: float = 4.0) -> Optional[float]:
    """The BCB's official closing USD→BRL for ``day`` (or the last business day before it).

    Returns ``None`` rather than raising: this is one of five resolution steps and the caller has
    somewhere to fall back to. The mid rate (buy+sell)/2 is used — neither side of the spread is
    the right one for restating a cost that was never actually converted.
    """
    try:
        import httpx
    except ImportError:
        # Said out loud: without the extra every day resolves to an estimate, and an estimate
        # looks exactly like a rate.
        logger.warning("event=fx_ptax_unavailable reason=httpx_not_installed")
        return None
    try:
        ref = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        for back in range(_PTAX_MAX_LOOKBACK_DAYS):
            probe = ref - timedelta(days=back)
            try:
                resp = await client.get(_PTAX_URL.format(mmddyyyy=probe.strftime("%m-%d-%Y")))
                resp.raise_for_status()
                rows = (resp.json() or {}).get("value") or []
            except Exception as exc:                        # noqa: BLE001 — never fatal
                logger.warning("event=fx_ptax_error day=%s error=%s",
                               probe.date(), type(exc).__name__)
                return None
            if not rows:
                continue                                    # weekend / holiday → walk back
            buy = usable_rate(rows[0].get("cotacaoCompra"))
            sell = usable_rate(rows[0].get("cotacaoVenda"))
            rate = (buy + sell) / 2 if (buy and sell) else (buy or sell)
            if rate:
                logger.info("event=fx_ptax_ok requested=%s quoted=%s rate=%.4f",
                            day, probe.date(), rate)
                return rate
    return None


class DailyFxRates:
    """Resolves (and caches) the USD→BRL rate of a UTC day. Safe to share across the process.

    ``fallback`` is the fixed rate, and it is required: a number typed into a library months ago
    is nobody's exchange rate, so whoever runs this chooses it. ``enabled=False`` PINS it — an
    air-gapped deployment, or a contractual rate: no lookups at all, a supported configuration
    and not a degraded one. ``fetcher`` replaces the network call (``None`` = never fetch).

    A ``fallback`` that is not a finite, positive number raises ``ValueError``: every other step
    can be refused and fall forward, and this is what they fall to.
    """

    def __init__(self, *, fallback: float, store: Optional[Any] = None,
                 fetcher: Any = fetch_ptax, enabled: bool = True) -> None:
        fixed = usable_rate(fallback)
        if fixed is None:
            raise ValueError("the fallback rate must be a finite number above zero")
        self._store = store
        self._fallback = fixed
        self._fetcher = fetcher
        self._enabled = enabled
        self._cache: "dict[str, tuple[float, str]]" = {}
        self._lock = asyncio.Lock()

    async def rate_for(self, day: str) -> float:
        return (await self.resolve(day))[0]

    async def resolve(self, day: str) -> "tuple[float, str]":
        """``(rate, source)`` — ``source`` names the step that answered (``cache``, ``store``,
        ``bcb-ptax``, ``stale``, ``fallback`` or ``pinned``), so a caller can tell a real quote
        from an estimate; see :data:`LIVE_SOURCES`. ``cache`` is a real quote read again; an
        estimate read again still says what it is."""
        cached = self._cache.get(day)
        if cached:
            return self._from_cache(cached)
        async with self._lock:
            cached = self._cache.get(day)            # somebody may have filled it while we waited
            if cached:
                return self._from_cache(cached)
            rate, source = await self._resolve(day)
            self._cache[day] = (rate, source)
            return rate, source

    @staticmethod
    def _from_cache(cached: "tuple[float, str]") -> "tuple[float, str]":
        rate, origin = cached
        return rate, ("cache" if origin in LIVE_SOURCES else origin)

    async def today(self) -> float:
        return await self.rate_for(today_utc())

    def seed_fallback(self, day: Optional[str] = None) -> float:
        """Record the fallback for ``day`` as if it had been resolved.

        For a caller that gave up waiting on :meth:`probe`: a cancelled ``resolve`` never reaches
        the cache, so without this the first metered request repeats the same lookup — with no
        timeout this time, and with every concurrent request queued behind the lock."""
        self._cache[day or today_utc()] = (self._fallback, "fallback")
        return self._fallback

    async def probe(self) -> "tuple[float, str]":
        """Resolve today's rate and say where it came from — for a start-up check.

        A deployment whose egress blocks the BCB would otherwise run on the fixed fallback
        forever, with one WARNING a day as the only evidence."""
        return await self.resolve(today_utc())

    async def _resolve(self, day: str) -> "tuple[float, str]":
        # Pinned means PINNED: an operator who turned the lookup off with a contractual rate must
        # get that rate, not the last quote that happens to be in the table. The stale step below
        # is for a lookup that FAILED, not for one turned off — and after the first successful
        # fetch the table is never empty again, so consulting it here would make the pin
        # unreachable.
        if not self._enabled:
            return self._fallback, "pinned"
        if self._store is not None:
            stored = await self._ask("store", self._store.get(day))
            if stored:
                return stored, "store"
        if self._fetcher is not None:
            fetched = await self._ask("fetcher", self._fetcher(day))
            if fetched:
                if self._store is not None:
                    await self._safe(self._store.put(day, fetched, source="bcb-ptax"))
                return fetched, "bcb-ptax"
        # Stale beats wrong: yesterday's real rate is a far better estimate of today's than a
        # constant someone configured months ago.
        latest = await self._ask("latest", self._store.latest()) if self._store is not None else None
        if latest:
            logger.warning("event=fx_stale_rate day=%s rate=%.4f — no quote for this day",
                           day, latest)
            return latest, "stale"
        logger.warning("event=fx_fallback_rate day=%s rate=%.4f", day, self._fallback)
        return self._fallback, "fallback"

    async def _ask(self, step: str, awaitable: Any) -> Optional[float]:
        """The step's answer as a rate, or ``None``. ``None`` from the step means "I have none"; a
        value that is not a rate is refused and said, and the next step answers."""
        value = await self._safe(awaitable)
        rate = usable_rate(value)
        if rate is None and value is not None:
            logger.warning("event=fx_rate_refused step=%s", step)
        return rate

    @staticmethod
    async def _safe(awaitable: Any) -> Any:
        """Await something that must never propagate — a rate is never worth failing a request."""
        try:
            return await awaitable
        except Exception as exc:                            # noqa: BLE001
            logger.warning("event=fx_lookup_failed error=%s", type(exc).__name__)
            return None
