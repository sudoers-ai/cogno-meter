"""Two companies that share a ledger, and one person who talks to both. Everything here is invented."""

from datetime import datetime, timezone
from types import SimpleNamespace

from cogno_meter.ledger import (InMemoryUsageEventStore, LedgerRules, RoomRules, StageRules,
                                UsageEvent)
from cogno_meter.reports import CostReports, reach_of_roles

#: A Wednesday, at 15:00.
NOW = datetime(2031, 5, 14, 15, tzinfo=timezone.utc).timestamp()
HOUR, DAY = 3600.0, 86_400.0
BAKERY, FLORIST = "bakery-one", "florist-two"
REACH = reach_of_roles(everyone={"owner"}, own={"clerk"})


def is_room(session_id, tenant_id):
    return session_id.startswith(f"{tenant_id}/room/")


RULES = LedgerRules(
    unstamped_rate=5.0,
    stages=StageRules(maintenance=frozenset({"memory"}), system=frozenset({"digest"}),
                      conversation=frozenset({"ego", "noumeno"})),
    rooms=RoomRules(is_room_line=is_room,
                    room_of=lambda s: s.split("/")[2] if "/room/" in s else None))


def used(tenant_id, person, ago_s, *, tokens=100, usd=0.02, stage="ego", model="m-small", session="",
         persona=""):
    at = NOW - ago_s
    return UsageEvent(tenant_id=tenant_id, period=datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m"),
                      stage=stage, model=model, modality="llm", tokens_in=tokens // 2,
                      tokens_out=tokens - tokens // 2, total_tokens=tokens, provider_cost_usd=usd,
                      identity_id=person, session_id=session, created_at=at, fx_usd_brl=5.0,
                      persona_id=persona)


ROWS = [
    # one turn of rosa's, today: two steps
    used(BAKERY, "rosa", 5 * HOUR, session=f"{BAKERY}/direct/rosa", persona="coach"),
    used(BAKERY, "rosa", 5 * HOUR, tokens=50, usd=0.01, stage="noumeno", session=f"{BAKERY}/direct/rosa"),
    # ivo, two days ago, in a room
    used(BAKERY, "ivo", 2 * DAY, tokens=400, usd=0.1, model="m-large", session=f"{BAKERY}/room/ovens/ivo",
         persona="host"),
    # nobody's: maintenance, yesterday
    used(BAKERY, "", DAY, tokens=30, usd=0.002, stage="memory", model="m-tiny"),
    # the other company, and the same person
    used(FLORIST, "rosa", HOUR, tokens=9_999, usd=9.0, model="m-florist", persona="florist-guide",
         session=f"{FLORIST}/room/garden/rosa"),
]


async def ledger(rows=ROWS, rules=RULES):
    store = InMemoryUsageEventStore(rules, clock=lambda: NOW)
    await store.record_many(rows)
    return store


class People:
    """The directory of both companies, each asked for its own."""

    def __init__(self, broken=False, extra=()):
        self.broken = broken
        self.rows = [person(BAKERY, "rosa", "Rosa Prado"), person(BAKERY, "ivo", "Ivo Lemos"),
                     person(FLORIST, "rosa", "Rosa of the Florist"), *extra]

    async def list_identities(self, tenant_id):
        if self.broken:
            raise ConnectionError("directory at 203.0.113.7 refused rosa@example.com")
        return [p for p in self.rows if p.tenant_id == tenant_id]


class Rooms:
    def __init__(self, broken=False, extra=()):
        self.broken = broken
        self.rows = [room(BAKERY, "ovens", "Morning ovens"), room(FLORIST, "garden", "Winter garden"),
                     *extra]

    async def list_groups(self, tenant_id):
        if self.broken:
            raise ConnectionError("registry at 203.0.113.7 refused rosa@example.com")
        return [r for r in self.rows if r.tenant_id == tenant_id]


def person(tenant_id, user_id, label):
    return SimpleNamespace(tenant_id=tenant_id, user_id=user_id, label=label)


def room(tenant_id, group_id, name):
    return SimpleNamespace(tenant_id=tenant_id, group_id=group_id, name=name)


def verdict(outcome, chosen=None, options=()):
    """What a search answers: the entries by their id. The other words in it are nobody's name."""
    return SimpleNamespace(outcome=outcome, chosen=chosen and SimpleNamespace(id=chosen),
                           options=[SimpleNamespace(id=i, label="made up", score=0.5) for i in options])


def search(query, entries, said="", near=False):
    """How an application may look for a name: the whole of it, whatever its case, and how it begins only for
    who may hear of a near one. "All but the ovens" leaves the ovens out."""
    typed = query.casefold()
    fits = ([i for i, label in entries if label.casefold() == typed]
            or [i for i, label in entries if near and label.casefold().startswith(typed)])
    if len(fits) != 1:
        return verdict("ask" if fits else "none", options=fits)
    left_out = f"all but {dict(entries)[fits[0]]}".casefold() in said.casefold()
    return verdict("left_out" if left_out else "sure", fits[0])


def watched(source, calls):
    """A ledger or a directory that writes down what it is asked for, in the order it is asked."""
    class Watched:
        def __getattr__(self, name):
            async def call(*args, **asked):
                calls.append((name, args, asked))
                return await getattr(source, name)(*args, **asked)
            return call
    return Watched()


def reports_over(store, **given):
    given = {"reach_of": REACH, "rules": RULES, "tz_name": "UTC", "people": People(), "rooms": Rooms(),
             "room_prefix_of": lambda t, r: f"{t}/room/{r.group_id}/", "clock": lambda: NOW, **given}
    return CostReports(store, **given)
