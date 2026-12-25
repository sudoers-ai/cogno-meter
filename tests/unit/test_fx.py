"""One rate per UTC day: the resolution order, and that nothing in it can fail a request.

No test here reaches the network: ``httpx`` is replaced by a scripted module, so the suite also
passes where the ``fx`` extra is not installed.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from types import ModuleType

import pytest

from cogno_meter import DailyFxRates, FxRateStore, InMemoryFxRateStore, fetch_ptax
from cogno_meter.fx import LIVE_SOURCES, today_utc

DAY = "2030-05-13"            # a Monday
SECRET = "host=db.internal password=hunter2"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """The default fetcher finds no client unless a test scripts one."""
    monkeypatch.setitem(sys.modules, "httpx", None)


def fetcher(rate, calls=None):
    async def _fetch(day):
        if calls is not None:
            calls.append(day)
        if isinstance(rate, Exception):
            raise rate
        return rate
    return _fetch


class BrokenStore:
    async def get(self, day):
        raise RuntimeError(SECRET)

    async def put(self, day, rate, *, source=""):
        raise RuntimeError(SECRET)

    async def latest(self):
        raise RuntimeError(SECRET)


async def stored(**rates) -> InMemoryFxRateStore:
    store = InMemoryFxRateStore()
    for day, rate in rates.items():
        await store.put(day.strip("d").replace("_", "-"), rate)
    return store


# ── resolution order ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_stored_rate_wins_and_nothing_is_fetched():
    calls = []
    store = await stored(d2030_05_13=5.17)
    fx = DailyFxRates(store=store, fetcher=fetcher(9.99, calls), fallback=1.0)
    assert await fx.resolve(DAY) == (5.17, "store")
    assert calls == []


@pytest.mark.asyncio
async def test_a_fetched_rate_is_cached_and_persisted():
    calls, sources = [], []

    class Recording(InMemoryFxRateStore):
        async def put(self, day, rate, *, source=""):
            sources.append(source)
            await super().put(day, rate, source=source)

    store = Recording()
    fx = DailyFxRates(store=store, fetcher=fetcher(5.25, calls), fallback=1.0)
    assert await fx.resolve(DAY) == (5.25, "bcb-ptax")
    assert await fx.resolve(DAY) == (5.25, "cache")
    assert calls == [DAY] and sources == ["bcb-ptax"]
    assert await store.get(DAY) == 5.25


@pytest.mark.asyncio
async def test_the_last_known_rate_beats_the_constant():
    store = await stored(d2030_05_01=5.10, d2030_05_10=5.22)
    fx = DailyFxRates(store=store, fetcher=fetcher(None), fallback=1.0)
    assert await fx.resolve(DAY) == (5.22, "stale")


@pytest.mark.asyncio
@pytest.mark.parametrize("store", [None, InMemoryFxRateStore(), BrokenStore()],
                         ids=["none", "empty", "broken"])
@pytest.mark.parametrize("fetch", [None, fetcher(None), fetcher(RuntimeError(SECRET))],
                         ids=["none", "no-quote", "broken"])
async def test_when_everything_misses_the_callers_rate_answers(store, fetch):
    assert await DailyFxRates(store=store, fetcher=fetch, fallback=4.2).resolve(DAY) == (
        4.2, "fallback")


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch", [None, fetcher(None), fetcher(0.0), fetcher(ValueError("x"))],
                         ids=["none", "no quote", "not a rate", "down"])
@pytest.mark.parametrize("known", [{}, {"d2030_05_10": 5.02}], ids=["empty", "stale"])
async def test_an_estimate_is_never_written_down_as_a_quote(known, fetch):
    """Tomorrow the store would answer it as the real rate of the day."""
    store = await stored(**known)
    before = dict(store._by_day)
    fx = DailyFxRates(store=store, fetcher=fetch, fallback=4.4)
    assert (await fx.resolve(DAY))[1] not in LIVE_SOURCES
    fx.seed_fallback(DAY)
    assert store._by_day == before


@pytest.mark.asyncio
async def test_a_fetched_rate_survives_a_store_that_cannot_write():
    fx = DailyFxRates(store=BrokenStore(), fetcher=fetcher(5.25), fallback=1.0)
    assert await fx.rate_for(DAY) == 5.25
    assert await DailyFxRates(fetcher=fetcher(5.25), fallback=1.0).rate_for(DAY) == 5.25


@pytest.mark.asyncio
async def test_pinned_means_pinned_even_with_quotes_in_the_store():
    """After the first successful fetch the store is never empty, so an empty one proves nothing."""
    calls = []
    store = await stored(d2030_05_13=5.90, d2030_05_10=5.80)
    fx = DailyFxRates(store=store, fetcher=fetcher(9.99, calls), fallback=4.2, enabled=False)
    assert await fx.resolve(DAY) == (4.2, "pinned")
    assert calls == []


def test_the_fixed_rate_must_be_given():
    with pytest.raises(TypeError):
        DailyFxRates()  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_lookup():
    calls = []

    async def slow(day):
        calls.append(day)
        await asyncio.sleep(0)
        return 5.25

    fx = DailyFxRates(fetcher=slow, fallback=1.0)
    assert await asyncio.gather(*(fx.rate_for(DAY) for _ in range(5))) == [5.25] * 5
    assert calls == [DAY]


# ── today, the start-up probe, and giving up on it ────────────────────────────────────────

def test_today_is_a_utc_day_key():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", today_utc())


@pytest.mark.asyncio
async def test_the_probe_resolves_today_and_names_its_source():
    calls = []
    fx = DailyFxRates(store=InMemoryFxRateStore(), fetcher=fetcher(5.25, calls), fallback=1.0)
    rate, source = await fx.probe()
    assert (rate, source) == (5.25, "bcb-ptax") and calls == [today_utc()]
    assert await fx.today() == 5.25


@pytest.mark.asyncio
@pytest.mark.parametrize("settings,first,later", [
    ({"store": {DAY: 5.17}}, "store", "cache"), ({"fetch": 5.25}, "bcb-ptax", "cache"),
    ({"store": {"2030-05-01": 5.1}}, "stale", "stale"), ({}, "fallback", "fallback"),
    ({"fetch": 5.25, "enabled": False}, "pinned", "pinned")])
async def test_an_estimate_is_still_an_estimate_when_it_is_read_again(settings, first, later):
    """The start-up probe reads first and a panel reads second: the second must not see "live"."""
    store = InMemoryFxRateStore()
    for day, rate in settings.get("store", {}).items():
        await store.put(day, rate)
    fx = DailyFxRates(store=store, fetcher=fetcher(settings.get("fetch")), fallback=4.2,
                      enabled=settings.get("enabled", True))
    rate, source = await fx.resolve(DAY)
    assert source == first
    assert [await fx.resolve(DAY) for _ in range(3)] == [(rate, later)] * 3
    assert (first in LIVE_SOURCES) is (later in LIVE_SOURCES) is (later == "cache")


@pytest.mark.asyncio
async def test_a_reader_that_waited_for_an_estimate_is_told_it_is_one():
    release = asyncio.Event()

    async def no_quote(day):
        await release.wait()

    fx = DailyFxRates(fetcher=no_quote, fallback=4.2)
    readers = [asyncio.create_task(fx.resolve(DAY)) for _ in range(3)]
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(*readers) == [(4.2, "fallback")] * 3


NOT_RATES = [0, 0.0, -5.2, float("nan"), float("inf"), float("-inf"), "nan", "inf", "five", b"", [5.2]]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", NOT_RATES, ids=repr)
async def test_what_is_not_a_rate_is_refused_at_every_step(bad, caplog):
    with pytest.raises(ValueError, match="fallback rate"):
        DailyFxRates(fallback=bad)
    store = InMemoryFxRateStore()
    await store.put(DAY, bad)                                       # read by day, and as the latest
    fx = DailyFxRates(store=store, fetcher=fetcher(bad), fallback=4.2)
    assert await fx.resolve(DAY) == (4.2, "fallback")
    assert [step for step in ("store", "fetcher", "latest")
            if f"event=fx_rate_refused step={step}" in caplog.text] == ["store", "fetcher", "latest"]
    assert await store.get(DAY) is bad                              # and nothing was persisted
    fx = DailyFxRates(store=store, fetcher=fetcher(5.25), fallback=4.2)
    assert await fx.resolve(DAY) == (5.25, "bcb-ptax")


@pytest.mark.asyncio
async def test_each_step_down_is_said_once_and_a_good_rate_says_nothing(caplog):
    class Odd(InMemoryFxRateStore):
        async def get(self, day):
            return "x"

        async def latest(self):
            return float("nan")

    await DailyFxRates(store=Odd(), fetcher=fetcher(0), fallback=4.2).resolve(DAY)
    assert caplog.messages == [f"event=fx_rate_refused step={step}" for step in (
        "store", "fetcher", "latest")] + [f"event=fx_fallback_rate day={DAY} rate=4.2000"]
    caplog.clear()
    await DailyFxRates(store=await stored(d2030_05_10=5.02), fetcher=None, fallback=4.2).resolve(DAY)
    assert caplog.messages == [f"event=fx_stale_rate day={DAY} rate=5.0200 — no quote for this day"]
    caplog.clear()
    await DailyFxRates(store=await stored(d2030_05_13=5.02), fetcher=None, fallback=4.2).resolve(DAY)
    await DailyFxRates(fetcher=fetcher(5.3), fallback=4.2).resolve(DAY)
    assert caplog.messages == []


@pytest.mark.asyncio
async def test_having_no_rate_is_not_a_refusal(caplog):
    await DailyFxRates(store=InMemoryFxRateStore(), fetcher=fetcher(None), fallback=4.2).resolve(DAY)
    assert "fx_rate_refused" not in caplog.text


@pytest.mark.asyncio
async def test_seeding_the_fallback_keeps_the_next_request_off_a_hanging_lookup():
    calls = []
    fx = DailyFxRates(fetcher=fetcher(9.99, calls), fallback=4.2)
    assert fx.seed_fallback() == 4.2
    assert await fx.probe() == (4.2, "fallback") and await fx.today() == 4.2 and calls == []
    assert fx.seed_fallback(DAY) == 4.2 and await fx.rate_for(DAY) == 4.2


@pytest.mark.asyncio
async def test_the_in_memory_store_satisfies_the_port():
    store = InMemoryFxRateStore()
    assert isinstance(store, FxRateStore)
    assert await store.latest() is None and await store.get(DAY) is None


# ── what reaches the log ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_failure_is_logged_by_class_and_never_by_its_text(caplog):
    caplog.set_level(logging.DEBUG, logger="cogno_meter")
    await DailyFxRates(store=BrokenStore(), fetcher=fetcher(ValueError(SECRET)),
                       fallback=4.2).rate_for(DAY)
    assert "event=fx_lookup_failed error=RuntimeError" in caplog.text
    assert "event=fx_lookup_failed error=ValueError" in caplog.text
    assert "event=fx_fallback_rate" in caplog.text
    assert "hunter2" not in caplog.text


# ── the central bank's quote ──────────────────────────────────────────────────────────────

class Bank:
    """A scripted ``httpx``: one answer per ``MM-DD-YYYY`` date, in the shape PTAX uses."""

    def __init__(self, monkeypatch, answers, *, fail=None):
        self.asked, self.timeout, bank = [], None, self

        class Response:
            def __init__(self, body):
                self.body = body

            def raise_for_status(self):
                if fail is not None:
                    raise fail

            def json(self):
                return self.body

        class AsyncClient:
            def __init__(self, timeout):
                bank.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url):
                assert url.startswith("https://olinda.bcb.gov.br/")
                date = re.search(r"'(\d\d-\d\d-\d{4})'", url)[1]
                bank.asked.append(date)
                return Response(answers.get(date, {"value": []}))

        module = ModuleType("httpx")
        module.AsyncClient = AsyncClient
        monkeypatch.setitem(sys.modules, "httpx", module)


def quote(buy, sell):
    return {"value": [{"cotacaoCompra": buy, "cotacaoVenda": sell}]}


@pytest.mark.asyncio
async def test_the_quote_is_the_mid_rate_of_the_day(monkeypatch):
    bank = Bank(monkeypatch, {"05-13-2030": quote(5.0, 5.2)})
    assert await fetch_ptax(DAY, timeout_s=1.5) == pytest.approx(5.1)
    assert bank.asked == ["05-13-2030"] and bank.timeout == 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("buy,sell", [(5.0, None), (None, 5.0), (5.0, 0), (-4.6, 5.0),
                                      (float("nan"), 5.0), (5.0, float("inf"))])
async def test_one_side_of_the_spread_is_enough(monkeypatch, buy, sell):
    Bank(monkeypatch, {"05-13-2030": quote(buy, sell)})
    assert await fetch_ptax(DAY) == 5.0


@pytest.mark.asyncio
async def test_a_weekend_walks_back_to_the_last_business_day(monkeypatch):
    bank = Bank(monkeypatch, {"05-10-2030": quote(5.0, 5.2)})
    assert await fetch_ptax("2030-05-12") == pytest.approx(5.1)
    assert bank.asked == ["05-12-2030", "05-11-2030", "05-10-2030"]


@pytest.mark.asyncio
async def test_the_walk_back_ends_after_a_week(monkeypatch):
    bank = Bank(monkeypatch, {"05-13-2030": quote(0, 0), "05-06-2030": quote(5.0, 5.2)})
    assert await fetch_ptax(DAY) is None
    assert len(bank.asked) == 7


@pytest.mark.asyncio
async def test_an_outage_answers_none_and_logs_only_the_class(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="cogno_meter")
    bank = Bank(monkeypatch, {}, fail=ConnectionError(SECRET))
    assert await fetch_ptax(DAY) is None
    assert len(bank.asked) == 1
    assert "event=fx_ptax_error day=2030-05-13 error=ConnectionError" in caplog.text
    assert "hunter2" not in caplog.text


@pytest.mark.asyncio
async def test_a_day_that_is_not_a_date_asks_nobody(monkeypatch):
    bank = Bank(monkeypatch, {})
    assert await fetch_ptax("yesterday") is None and bank.asked == []


@pytest.mark.asyncio
async def test_without_the_extra_the_missing_client_is_said_out_loud(caplog):
    """The default fetcher, with no ``httpx`` to import (see ``no_network``)."""
    caplog.set_level(logging.WARNING, logger="cogno_meter")
    assert await DailyFxRates(fallback=4.2).resolve(DAY) == (4.2, "fallback")
    assert "event=fx_ptax_unavailable reason=httpx_not_installed" in caplog.text
