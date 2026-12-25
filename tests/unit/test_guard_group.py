"""The rooms that cost the most, and the difference between "nothing" and "not measured"."""

from types import SimpleNamespace as Row

import pytest

from cogno_meter.guard import top_group_spend

NAN, INF = float("nan"), float("inf")
UNMEASURED = {"measured": False, "window_hours": 6, "overlaps_top_identities": True,
              "total_cost_brl": None, "group_count": None, "groups": []}


class Usage:
    def __init__(self, rows=(), stages=(), fails=False):
        self.rows, self.stages, self.fails, self.calls = rows, stages, fails, []

    async def spend_breakdown(self, tenant_id, **kw):
        self.calls.append(("cut", tenant_id, kw))
        if self.fails:
            raise RuntimeError("room 777 of acme")
        return Row(groups=self.rows, group_count=11)

    async def by_stage(self, tenant_id, *, since):
        self.calls.append(("stages", tenant_id, since))
        return [Row(provider_cost_brl=c) for c in self.stages]


class Rooms:
    async def list_groups(self, tenant_id):
        return [Row(group_id=1, name=" Garden "), Row(group_id="2", name=None)]


def room(key, cost, turns=3):
    return Row(key=key, turns=turns, tokens=40, cost_brl=cost)


async def ask(usage, groups=None, tenant_id="acme", **kw):
    args = {"now": 100_000.0, "limit": 2, "window_hours": 6, **kw}
    return await top_group_spend(usage, Rooms() if groups is None else groups, tenant_id, **args)


async def test_each_room_by_its_registered_name_and_share():
    usage = Usage([room("1", 3.0), room("2", 1.0, turns=None), room("9", 0.0)], [5.0, 3.0])
    assert await ask(usage) == {
        "measured": True, "window_hours": 6, "overlaps_top_identities": True, "total_cost_brl": 8.0,
        "group_count": 11, "groups": [
            {"name": "Garden", "turns": 3, "total_tokens": 40, "cost_brl": 3.0, "share_pct": 37.5},
            {"name": None, "turns": None, "total_tokens": 40, "cost_brl": 1.0, "share_pct": 12.5},
            {"name": None, "turns": 3, "total_tokens": 40, "cost_brl": 0.0, "share_pct": 0.0}]}
    since = 100_000.0 - 6 * 3_600
    assert usage.calls == [("cut", "acme", {"granularity": "group", "since": since,
                                            "until": 100_000.0, "limit": 2}),
                           ("stages", "acme", since)]


async def test_nothing_spent_is_measured_and_has_no_share():
    got = await ask(Usage([room("1", 0.0)]))
    assert (got["measured"], got["total_cost_brl"], got["groups"][0]["share_pct"]) == (True, 0, None)


async def test_a_small_total_still_has_shares():
    got = await ask(Usage([room("1", 0.1)], [0.4]))
    assert got["groups"][0]["share_pct"] == 25.0


async def test_a_ledger_without_rooms_is_not_a_failed_read(caplog):
    await ask(object())
    await top_group_spend(Usage(), None, "acme", now=9.0, limit=2, window_hours=6)
    assert caplog.records == []


async def test_what_was_not_read_is_not_zero(caplog):
    assert await ask(Usage(fails=True)) == UNMEASURED
    assert "error=RuntimeError" in caplog.text and "777" not in caplog.text
    assert await ask(object()) == UNMEASURED
    assert await top_group_spend(Usage(), None, "acme", now=9.0, limit=2, window_hours=6) == UNMEASURED


@pytest.mark.parametrize("cost", [None, NAN, INF, -1.0, True, "3"],
                         ids=["none", "nan", "inf", "negative", "bool", "text"])
async def test_a_cost_that_is_not_a_number_is_not_measured(cost):
    assert await ask(Usage([room("1", cost)], [5.0])) == UNMEASURED
    assert await ask(Usage([room("1", 1.0)], [5.0, cost])) == UNMEASURED
    assert await ask(Usage([room("1", cost)])) == UNMEASURED


@pytest.mark.parametrize("kw", [{"limit": 0}, {"limit": None}, {"limit": -1}, {"limit": "5"},
                                {"window_hours": 0}, {"window_hours": NAN}, {"window_hours": None},
                                {"now": None}, {"now": INF}, {"tenant_id": ""}, {"tenant_id": None}],
                         ids=lambda kw: "-".join(f"{k}={v}" for k, v in kw.items()))
async def test_bad_arguments_raise(kw):
    usage = Usage()
    with pytest.raises(ValueError):
        await ask(usage, **kw)
    assert usage.calls == []
