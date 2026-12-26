"""The audit trail of one company, read back, and the secrets that are taken out of it."""

import hashlib
import json
import re
from dataclasses import FrozenInstanceError, fields
from types import SimpleNamespace

import pytest
from growth import assert_linear, steps
from reports_world import BAKERY, FLORIST, HOUR, NOW

from cogno_meter.reports import (REFUSED, UNREAD, ClosedView, OpenView, TrailReports, matches_action,
                                 matches_action_or_whole_id, redact_secrets)
from cogno_meter.reports.trail import MAX_PAGES

ASK = {"tenant_id": BAKERY, "role": "owner"}
VIEW = ClosedView(detail_keys=("outcome", "count", "role"), system_actors=frozenset({"System"}),
                  system_prefixes=("Agent:",), login_prefixes=("panel-",))


def row(ago_h=1.0, action="INVITE_SENT", actor="rosa", target="ivo", detail="", tenant_id=BAKERY, **more):
    return SimpleNamespace(**{"tenant_id": tenant_id, "action": action, "actor": actor, "target": target,
                              "detail": detail, "created_at": NOW - ago_h * HOUR, "id": 0, **more})


class Trail:
    def __init__(self, *rows):
        self.rows, self.asked = rows, []

    async def recent(self, tenant_id, *, limit, offset):
        self.asked.append((tenant_id, limit, offset))
        return self.rows[offset:offset + limit]


def trail_of(*rows, view=VIEW, may_read=lambda role: role == "owner", trail=None):
    return TrailReports(trail or Trail(*rows), may_read=may_read, view=view, clock=lambda: NOW)


# ── who may read it ───────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("may_read", [None, lambda role: 1, lambda role: "yes", lambda role: 1 / 0,
                                      lambda role: role == "somebody else"],
                         ids=["absent", "one", "a word", "failing", "another role"])
async def test_only_a_clear_yes_opens_the_trail(may_read):
    trail = Trail(row())
    answer = await trail_of(trail=trail, may_read=may_read).read(**ASK)
    assert (answer.status, answer.text) == (REFUSED, "Access denied: audit logs are restricted to staff.")
    assert trail.asked == []


@pytest.mark.parametrize("tenant_id", ["", " ", None])
async def test_no_company_no_trail(tenant_id):
    trail = Trail(row())
    answer = await trail_of(trail=trail).read(tenant_id=tenant_id, role="owner")
    assert (answer.status, trail.asked) == (REFUSED, [])


async def test_a_trail_that_is_not_there_is_not_an_empty_one():
    none = TrailReports(None, may_read=lambda role: True)
    answer = await none.read(**ASK)
    assert (answer.status, answer.text) == (UNREAD, "Audit log store is unavailable.")
    empty = await trail_of().read(**ASK)
    assert (empty.measured, empty.text) == (True, "No audit events recorded for tenant 'bakery-one'.")


async def test_a_row_of_another_company_spoils_the_read(caplog):
    for rows in ((row(), row(tenant_id=FLORIST)), (row(tenant_id=FLORIST, ago_h=900),),
                 (row(tenant_id=None),)):
        answer = await trail_of(*rows).read(**ASK)
        assert (answer.status, answer.text) == (
            UNREAD, "Error querying tenant audit logs (audit_read_failed).")
    assert set(caplog.messages) == {"event=trail_report_failed error=_Mixed"}


async def test_a_trail_that_is_down_keeps_its_words_out_of_the_answer_and_of_the_log(caplog):
    class Down:
        async def recent(self, tenant_id, *, limit, offset):
            raise ConnectionError("203.0.113.7 refused rosa@example.com")

    answer = await trail_of(trail=Down()).read(**ASK)
    assert answer.status == UNREAD
    assert caplog.messages == ["event=trail_report_failed error=ConnectionError"]
    assert "203" not in answer.text + caplog.text and "rosa" not in answer.text + caplog.text


# ── the window, and the walk ──────────────────────────────────────────────────────────────
async def test_the_window_is_applied_to_every_row():
    rows = [row(1, "NEW"), row(24, "EDGE"), row(24.001, "OLD"), row(0.5, "AFTER_OLD")]
    text = (await trail_of(*rows).read(**ASK)).text
    assert "NEW" in text and "EDGE" in text and "OLD" not in text
    assert "last 1h" in (await trail_of(*rows).read(**ASK, period_hours=0)).text
    assert (await trail_of(row(30)).read(**ASK)).text == "No audit events in the last 24h."


@pytest.mark.parametrize("hours, limit", [("x", None), (-4, -1), (None, 0), (float("nan"), float("inf"))])
async def test_a_window_or_a_limit_that_is_no_number_is_the_smallest(hours, limit):
    trail = Trail(row(0.5), row(0.6))
    text = (await trail_of(trail=trail).read(**ASK, period_hours=hours, limit=limit)).text
    assert "Top 1 events of the last 1h" in text and trail.asked == [(BAKERY, 3, 0)]


async def test_the_walk_is_bounded():
    trail = Trail(*[row(0.001 * i, id=i + 1) for i in range(700)])
    text = (await trail_of(trail=trail).read(**ASK, period_hours=10**9, limit=10**9)).text
    assert "Top 200 events of the last 8784h" in text and trail.asked == [(BAKERY, 600, 0)]


async def test_a_walk_that_stops_early_says_what_it_did_not_read():
    trail = Trail(*[row(0.001 * i, id=i + 1) for i in range(100)])
    text = (await trail_of(trail=trail).read(**ASK, query="REFUND", limit=1)).text
    assert text == ("No audit events matching 'REFUND' in the last 24h.\n(The search stopped after 30 rows; "
                    "older rows of the last 24h were not read.)")
    # one page more than it reads, only to know whether there is one
    assert trail.asked == [(BAKERY, 3, 3 * n) for n in range(MAX_PAGES + 1)]


class Cutting(Trail):
    """A store with a page of its own, shorter than the one it is asked for."""

    def __init__(self, *rows, most):
        super().__init__(*rows)
        self.most = most

    async def recent(self, tenant_id, *, limit, offset):
        return await super().recent(tenant_id, limit=min(limit, self.most), offset=offset)


@pytest.mark.parametrize("most", [1, 4, 29])
async def test_a_store_that_cuts_a_page_short_is_read_to_its_end(most):
    rows = [row(0.01 * i, "PURGE" if i in (0, 5, 8) else "LOGIN", id=i + 1) for i in range(9)]
    trail = Cutting(*rows, most=most)
    text = (await trail_of(trail=trail).read(**ASK, query="PURGE")).text
    assert text.count("[PURGE]") == 3 and "stopped" not in text
    offsets = [offset for _, _, offset in trail.asked]
    assert offsets == [*range(0, 9, most), 9]


async def test_a_short_page_is_not_the_end_of_the_trail():
    trail = Cutting(*[row(0.001 * i, id=i + 1) for i in range(100)], most=2)
    text = (await trail_of(trail=trail).read(**ASK, query="REFUND")).text
    assert text == ("No audit events matching 'REFUND' in the last 24h.\n(The search stopped after 20 rows; "
                    "older rows of the last 24h were not read.)")


@pytest.mark.parametrize("rows, stopped", [(29, False), (30, False), (31, True)])
async def test_a_walk_says_it_stopped_only_when_there_was_more(rows, stopped):
    trail = Trail(*[row(0.001 * i, id=i + 1) for i in range(rows)])
    text = (await trail_of(trail=trail).read(**ASK, query="REFUND", limit=1)).text
    assert ("stopped after 30 rows" in text) is stopped


async def test_an_answer_that_is_no_page_is_not_the_end_of_the_trail():
    class NoPage:
        async def recent(self, tenant_id, *, limit, offset):
            return None

    assert (await trail_of(trail=NoPage()).read(**ASK)).status == UNREAD


async def test_a_store_that_never_ends_is_left():
    class Endless(Trail):
        async def recent(self, tenant_id, *, limit, offset):
            self.asked.append((tenant_id, limit, offset))
            return [row(0.001, id=1)]

    trail = Endless()
    text = (await trail_of(trail=trail).read(**ASK, query="REFUND")).text
    assert "stopped after 10 rows" in text and len(trail.asked) == MAX_PAGES + 1


async def test_rows_with_no_number_are_told_apart_by_what_they_say():
    rows = [row(1), row(2), row(2)]
    for each in rows:
        del each.id
    assert (await trail_of(*rows).read(**ASK)).text.count("INVITE_SENT") == 2


async def test_ten_rows_unless_told():
    text = (await trail_of(*[row(0.1 * i, id=i + 1) for i in range(12)]).read(**ASK)).text
    assert text.count("INVITE_SENT") == 10


@pytest.mark.parametrize("rows, limit", [(30, 10), (31, 11), (7, 3), (3, 1)])
async def test_a_walk_that_reached_its_end_says_nothing(rows, limit):
    reader = trail_of(*[row(0.001 * i, id=i + 1) for i in range(rows)])
    for query in ("INVITE", "REFUND"):
        text = (await reader.read(**ASK, query=query, limit=limit)).text
        assert "stopped" not in text and "recorded" not in text


async def test_a_row_written_between_two_pages_is_not_listed_twice():
    class Moving(Trail):
        async def recent(self, tenant_id, *, limit, offset):
            page = await super().recent(tenant_id, limit=limit, offset=offset)
            self.rows = (row(0.01, "NEWER", id=99), *self.rows)
            return page

    for ids in (range(1, 8), [0] * 7, [None] * 7, [True] * 7):
        trail = Moving(*[row(i, f"ACTION_{i}", id=n) for i, n in zip(range(1, 8), ids)])
        text = (await trail_of(trail=trail).read(**ASK, query="ACTION_", limit=2)).text
        assert text.count("[ACTION_") == 2
        trail = Moving(*[row(i, f"ACTION_{i}" if i > 2 else "OTHER", id=n) for i, n in zip(range(1, 8), ids)])
        text = (await trail_of(trail=trail).read(**ASK, query="ACTION_", limit=2)).text
        assert [text.count(f"[ACTION_{i}]") for i in (3, 4, 5)] == [1, 1, 0]


async def test_two_rows_that_only_look_alike_are_two():
    text = (await trail_of(row(id=1), row(id=2)).read(**ASK)).text
    assert text.count("INVITE_SENT") == 2
    text = (await trail_of(row(id=1), row(id=1, target="eva")).read(**ASK)).text
    assert text.count("INVITE_SENT") == 1
    assert (await trail_of(row(), row()).read(**ASK)).text.count("INVITE_SENT") == 1
    assert (await trail_of(row(), row(1.5)).read(**ASK)).text.count("INVITE_SENT") == 2


@pytest.mark.parametrize("at", [None, float("nan"), float("inf"), True, "2031-05-14"])
async def test_a_row_with_no_time_is_counted_and_left_out(at):
    answer = await trail_of(row(created_at=at), row(2, "KEPT")).read(**ASK)
    assert "INVITE_SENT" not in answer.text and "KEPT" in answer.text
    assert answer.text.endswith("\n(1 rows have no readable time and were left out.)")


# ── what a closed line shows ──────────────────────────────────────────────────────────────
async def test_a_closed_line_shows_kinds_and_not_people():
    rows = [row(1, actor="system", target="rosa", detail='{"outcome": "ok", "name": "Rosa Prado", "count": 2}'),
            row(2, "LOGIN", actor="owner@example.com", target=""), row(3, actor="Panel-3", target="ivo"),
            row(4, actor="agent:7", target=None, detail="Rosa Prado wrote")]
    text = (await trail_of(*rows).read(**ASK, staff_ids=frozenset({"ivo"}))).text
    assert text == (
        "System Audit Logs (Tenant: bakery-one, Top 4 events of the last 24h; parties as class, detail as "
        'closed keys):\n- [INVITE_SENT] Actor: system Target: contact - {"outcome": "ok", "count": 2}\n'
        "- [LOGIN] Actor: panel_login\n- [INVITE_SENT] Actor: panel_login Target: staff\n"
        "- [INVITE_SENT] Actor: system - detail_len=16")


async def test_a_reference_tells_the_same_party_in_two_rows():
    view = ClosedView(reference=lambda v: hashlib.sha256(v.encode()).hexdigest()[:12])
    text = (await trail_of(row(1), row(2, target="rosa"), view=view).read(**ASK)).text
    one = hashlib.sha256(b"rosa").hexdigest()[:12]
    assert "; parties as class:ref, " in text and text.count(f"contact:{one}") == 3
    assert "contact:ivo" not in text and ": rosa" not in text


async def test_a_closed_search_does_not_say_whether_somebody_is_there():
    reader = trail_of(row(detail="Rosa Prado"))
    for query in ("rosa", "ivo", "Rosa Prado", "os"):
        assert (await reader.read(**ASK, query=query)).text == (
            f"No audit events matching '{query}' in the last 24h.")
    assert "INVITE_SENT" in (await reader.read(**ASK, query=" invite ")).text


@pytest.mark.parametrize("party, kind", [
    ("", ""), ("  ", ""), (None, ""), ("SYSTEM", "system"), ("agent:x", "system"), ("the agent:x", "contact"),
    ("a@example.com", "panel_login"), ("PANEL-1", "panel_login"), ("ivo", "staff"), (" ivo ", "staff"),
    ("rosa", "contact")])
def test_the_kind_of_a_party(party, kind):
    assert VIEW.kind_of(party, frozenset({"ivo"})) == kind


@pytest.mark.parametrize("detail, shown", [
    ("", ""), ("{}", ""), ('{"name": "Rosa"}', ""), ('{"outcome": true}', '{"outcome": true}'),
    ('{"role": "\\u00e1rbitro"}', '{"role": "árbitro"}'),
    ('{"outcome": {"name": "Rosa"}, "count": null, "role": ["x"]}', ""), ("[1]", "detail_len=3"),
    ("Rosa", "detail_len=4"), ("null", "detail_len=4"), ('{"role": "' + "z" * 41 + '"}',
                                                         '{"role": "' + "z" * 40 + '"}'),
    ("[" * 100_000, "detail_len=100000")],
    ids=["blank", "empty", "unlisted", "boolean", "accents", "nested", "a list", "no json", "null", "long", "deep"])
def test_the_detail_of_a_closed_line(detail, shown):
    assert VIEW.detail_of(detail) == shown


@pytest.mark.parametrize("given", [{"system_prefixes": ("",)}, {"login_prefixes": ("a", "")},
                                   {"detail_keys": "outcome"}, {"system_actors": "system"},
                                   {"login_prefixes": (1,)}],
                         ids=["blank system", "blank login", "a text", "a text of actors", "a number"])
def test_a_view_that_would_open_by_mistake_does_not_build(given):
    with pytest.raises((TypeError, ValueError)):
        ClosedView(**given)


@pytest.mark.parametrize("kind", [ClosedView, OpenView], ids=lambda kind: kind.__name__)
def test_what_was_checked_cannot_be_changed_afterwards(kind):
    first = fields(kind)[0].name
    with pytest.raises(FrozenInstanceError):
        setattr(object.__new__(kind), first, "changed")


# ── what an open line shows ───────────────────────────────────────────────────────────────
async def test_an_open_line_shows_the_ids_and_the_masked_detail():
    rows = [row(1, detail="token=abc\nnote"), row(2, target="", detail="")]
    text = trail_of(*rows, view=OpenView(detail_of=lambda d: d)).read(**ASK)
    assert (await text).text == (
        "System Audit Logs (Tenant: bakery-one, Top 2 events of the last 24h):\n"
        "- [INVITE_SENT] Actor: rosa [Target: ivo] - token=***REDACTED*** note\n- [INVITE_SENT] Actor: rosa")
    assert "note" not in (await trail_of(*rows, view=OpenView()).read(**ASK)).text


async def test_a_detail_is_masked_before_it_is_cut():
    detail = "x" * 990 + " password=" + "s" * 60
    shown = (await trail_of(row(detail=detail), view=OpenView(detail_of=lambda d: d)).read(**ASK)).text
    assert "=s" not in shown and len(shown) < 1_150
    whole = OpenView(detail_of=lambda d: d, whole_detail=True)
    text = (await trail_of(row(detail="a\n" + "b" * 3_000), view=whole).read(**ASK)).text
    assert "a\n" + "b" * 3_000 in text
    with pytest.raises((TypeError, ValueError)):
        OpenView(whole_detail=1)


async def test_a_party_cannot_write_a_line_of_its_own():
    for view in (OpenView(), VIEW):
        text = (await trail_of(row(action="A\nB", actor="x\ny", target="z\n- [PAID]"), view=view).read(**ASK)).text
        assert len(text.splitlines()) == 2


def test_what_a_query_finds():
    event = row(detail="secret word")
    assert all(matches_action(event, q) for q in ("", " ", None, "invite", "SENT"))
    assert not any(matches_action(event, q) for q in ("rosa", "ivo", "secret", "INVITED"))
    assert all(matches_action_or_whole_id(event, q) for q in ("", "ROSA", " ivo ", "sent"))
    assert not any(matches_action_or_whole_id(event, q) for q in ("ros", "iv", "secret", "rosa ivo"))
    assert not matches_action(row(action=None), "none")


async def test_a_row_with_no_detail_has_none():
    for view in (VIEW, OpenView(detail_of=lambda d: d)):
        text = (await trail_of(row(detail=None), view=view).read(**ASK)).text
        assert "None" not in text and "detail_len" not in text


# ── secrets ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, masked", [
    ("api_key=abc def", "api_key=***REDACTED***"), ("API-KEY: x\nnext", "API-KEY: ***REDACTED***\nnext"),
    ('{"password": "a, b", "n": 1}', '{"password": "***REDACTED***", "n": 1}'),
    ("{'jwt':'a.b'}", "{'jwt':'***REDACTED***'}"), ('token="never closed, n=1', 'token="***REDACTED***'),
    ('password="a\\"b" and more', 'password="***REDACTED***" and more'),
    ("aws_secret_access_key = x", "aws_secret_access_key = ***REDACTED***"),
    ("sent Bearer abc.def-123 ok", "sent Bearer ***REDACTED*** ok"),
    ("a bearer  token=zq7-Xk9 x", "a bearer ***REDACTED***"),
    ("the bearer of bad news", "the bearer of bad news"), ("bearer abcdefgh", "bearer abcdefgh"),
    ('{"jwt": "a", "token": "Bearer zq7-Xk9mPl2Q", "n": 1}', '{"jwt": "***REDACTED***", "token": "***REDACTED***", "n": 1}'),
    ("://u:zq7@h", "://u:***REDACTED***@h"),
    ("a password was changed", "a password was changed"), ("", ""), (None, "")])
def test_what_is_masked(text, masked):
    assert redact_secrets(text) == masked


SPOKEN = ("API Key", "Access Key", "Secret Key", "private key", "AWS secret access key", "senha", "SENHA")


@pytest.mark.parametrize("key", SPOKEN)
def test_a_key_is_read_as_people_write_it(key):
    assert redact_secrets(f"the {key}: zq7-Xk9\nnext") == f"the {key}: ***REDACTED***\nnext"
    assert redact_secrets(f"the {key} = 'zq7-Xk9' ok") == f"the {key} = '***REDACTED***' ok"
    assert redact_secrets(f"the {key} was changed") == f"the {key} was changed"


@pytest.mark.parametrize("secret", ["zq7-Xk9", 'a "quoted" one', "ends in a backslash\\", "it's, one", "\\\"", "é\n x", ""])
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_secret_inside_json_inside_json(secret, depth):
    """Whatever the depth, what comes back is the same JSON with the value masked."""
    text = json.dumps({"password": secret, "n": 1, "note": "kept"})
    for _ in range(depth):
        text = json.dumps({"detail": text, "after": "kept too"})
    found = json.loads(redact_secrets(text))
    for _ in range(depth):
        assert found["after"] == "kept too"
        found = json.loads(found["detail"])
    assert found == {"password": "***REDACTED***", "n": 1, "note": "kept"}


@pytest.mark.parametrize("text, masked", [
    ('\\"token\\": \\"never closed, n=1\nnext', '\\"token\\": \\"***REDACTED***\nnext'),
    ('\\"token\\": \\"cut" and more', '\\"token\\": \\"***REDACTED***'),
    ('\\"token\\": "another depth" x', '\\"token\\": "***REDACTED***'),
    ('token=\\"no key was quoted\\" x', "token=***REDACTED***"),
    ('the API key: "token": "zq7" x\nnext', 'the API key: "***REDACTED***\nnext'),
    ('token="a\rzq7" : x\nnext', 'token="***REDACTED***\nnext'),
    ('token="never closed\nthe "next" line', 'token="***REDACTED***\nthe "next" line'),
    ('token\\=\\"a\\" x', "token\\=***REDACTED***"),
    ('\\\\"token\\\\": \\\\"no such depth\\\\" x', '\\\\"token\\\\": ***REDACTED***')],
    ids=["open", "cut by the text around it", "two depths", "no quoted key", "a key where the value is",
         "a line break of its own", "closed on another line", "a backslash and no quote", "two backslashes"])
def test_a_value_with_no_clear_end_is_masked_to_the_end_of_its_line(text, masked):
    assert redact_secrets(text) == masked


@pytest.mark.parametrize("key", ["Authorization", "senha", "API Key", "token"])
@pytest.mark.parametrize("fold", ["\n", "\r", "\r\n  ", " \n\t"],
                         ids=["a line break", "a carriage return", "an indented line", "a space before it"])
def test_a_bearer_token_on_the_next_line_is_masked_with_its_key(key, fold):
    assert redact_secrets(f"{key}: Bearer{fold}zq7-Xk9mPl2Q\nHost: a.example") == f"{key}: ***REDACTED***\nHost: a.example"


@pytest.mark.parametrize("value", ["5", "-1.50", "null", "true"])
def test_a_value_with_no_quotes_takes_the_rest_of_its_line(value):
    assert redact_secrets(f'{{"token": {value}, "user": "rosa"}}\nnext') == '{"token": ***REDACTED***\nnext'
    assert redact_secrets(f'[{{\\"token\\": {value} }}] ok') == '[{\\"token\\": ***REDACTED***'


@pytest.mark.parametrize("text, masked", [
    ('token="a\rzq7\\" b', 'token="***REDACTED***'), ("token=a\rzq7\r\nnext\r", "token=***REDACTED***\r\nnext\r"),
    ("senha: a token=\nzq7", "senha: ***REDACTED***\n***REDACTED***"),
    ("secret='a' : password=\nzq7", "secret='***REDACTED***\n***REDACTED***"),
    ('\\"token\\": \\"a password=b\\" zq7', '\\"token\\": \\"***REDACTED***'),
    ("senha='a token=b' zq7", "senha='***REDACTED***"), ("bearer senha=12", "bearer ***REDACTED***"),
    ("bearer xx-bearer 12345678", "bearer ***REDACTED***"),
    ('"token": 5, "note": "zq7"}', '"token": ***REDACTED***')],
    ids=["a carriage return in an open value", "a carriage return in a bare value", "a key at the end of a value",
         "a key at the end of an unclear value", "a key in a value of JSON inside JSON", "a key in a quoted value",
         "a token that ends in a key", "a token that ends in the word", "a number and what follows it"])
def test_what_one_key_hides_keeps_no_other_from_being_found(text, masked):
    assert redact_secrets(text) == masked


@pytest.mark.parametrize("password", ["zq7-Xk9", "a@b", "a:b", "a/b", "a/b@c", "p%40", 'q"q', "q'q", "***"])
@pytest.mark.parametrize("scheme, user", [("postgresql", "app"), ("redis", ""), ("postgresql+driver", "a.b-c"), ("https", "a%40b")])
def test_the_password_of_an_address_is_masked(scheme, user, password):
    text = f'to "{scheme}://{user}:{password}@db.example:5432/x?a=1", then {scheme}://{user}:{password}@h ok'
    assert redact_secrets(text) == (f'to "{scheme}://{user}:***REDACTED***@db.example:5432/x?a=1", then '
                                    f"{scheme}://{user}:***REDACTED***@h ok")


@pytest.mark.parametrize("text", [
    "https://shop.example:8443/users/rosa@example.com", "https://shop.example/a:b/rosa@example.com",
    "https://rosa@shop.example:80", "ask rosa@example.com at 10:30", "http://[2001:db8::1]:80/x",
    '{"url":"http://shop.example:80","by":"rosa@example.com"}', "://", "://:", "http://a:b"])
def test_an_address_with_no_password_stays_as_it_is(text):
    assert redact_secrets(text) == text


def test_a_key_block_is_masked_whole_even_when_it_never_ends():
    block = "-----BEGIN EC KEY-----\nMIIabc\nxyz\n-----END EC KEY-----"
    assert redact_secrets(f"a {block} b") == "a ***REDACTED PEM BLOCK*** b"
    assert redact_secrets(f"a {block[:35]}") == "a ***REDACTED PEM BLOCK***"


def test_a_masked_text_masks_the_same_again():
    text = json.dumps({"password": "one", "auth_token": "two", "note": "three"})
    assert redact_secrets(redact_secrets(text)) == redact_secrets(text)
    assert "one" not in redact_secrets(text) and "two" not in redact_secrets(text)


def filled(start, piece):
    """``n`` characters of ``piece``, again and again, after ``start``."""
    return lambda n: start + (piece * (n // len(piece) + 1))[:n]


HOSTILE = {
    "a run of backslashes": filled('password="', "\\"), "escaped quotes": filled('password="', '\\"'),
    "backslashes and single quotes": filled("password='", "\\\\'x"), "a value that never closes": filled('token="', "a"),
    "one key after another": filled("", 'token="a" '), "keys with no value": filled("", "token "),
    "a key and spaces": filled("token", " "), "a value of spaces": filled("token=", " "),
    "keys that open and never close": filled("", "token='a\n"), "key blocks that never end": filled("", "-----BEGIN A-----"),
    "key blocks that nearly end": filled("-----BEGIN A-----", "-----END A "), "bearers": filled("", "bearer "),
    "a bearer and line breaks": filled("bearer", "\n"), "bearers and line breaks": filled("", "bearer\n"),
    "a bearer and letters": filled("bearer ", "a"), "ordinary words": filled("", "a password was changed. "),
    "a key and backslashes": filled("token", "\\"), "backslashes before a value": filled("token=", "\\"),
    "escaped keys": filled("", '\\"token\\": \\"a\\", '), "escaped and never closed": filled('\\"token\\": \\"', "\\\\\\\\\""),
    "every depth, never closed": filled("", "".join(f'{s}"token{s}": {s}"a\r' for s in ("", "\\", "\\" * 3, "\\" * 7))),
    "keys in a value": filled('token="', "token=a "), "keys in values": filled("", "senha='a token=b' "),
    "keys that open in both quotes": filled("", "token='a senha=\""), "keys and carriage returns": filled("", "token=a\r"),
    "keys and no end of a quote": filled("token='", 'senha=\\"'), "a bearer after each key": filled("", "token: bearer\n1234567-"),
    "a token of bearers": filled("bearer ", "1-bearer"), "bearers in a chain": filled("", "bearer 1-"),
    "digits": filled('"token": ', "1"), "digits and spaces": filled('"token": 1', " "),
    "numbers": filled("", '"token": 1, '), "numbers and line breaks": filled("", '"token": 1\n\n\n\n'),
    "fractions": filled('"token": ', "1.1e"), "addresses": filled("", "x://a:b@c "), "one address": filled("x://a:", "b"),
    "addresses in one word": filled("", "x://a:b"), "addresses and signs": filled("", "x://a:b@"),
    "an address and quotes": filled("x://a:", "'\""), "a user and no end": filled("x://", "a"), "slashes": filled("", "://")}


@pytest.mark.parametrize("text_of", HOSTILE.values(), ids=HOSTILE)
def test_the_mask_costs_in_proportion_to_the_text(text_of):
    assert_linear(redact_secrets, text_of)


@pytest.mark.parametrize("text_of", HOSTILE.values(), ids=HOSTILE)
def test_twice_the_text_is_twice_the_steps(text_of):
    """Counted, so that it is the same on every machine."""
    counts = [steps(redact_secrets, text_of(size)) for size in (2_048, 4_096, 8_192, 16_384)]
    assert all(after <= 2.1 * before for before, after in zip(counts, counts[1:])), counts


def test_a_walk_inside_a_walk_is_more_than_twice_the_steps():
    def work(text):
        for at in range(len(text)):
            for ch in text[at:]:
                ch.isalpha()

    assert steps(work, "a" * 200) > 3.5 * steps(work, "a" * 100)


@pytest.mark.parametrize("pattern, text_of", [(r'"(?:\\.|[^"])*"', filled('"', "\\")), (r"a*b", filled("", "a"))],
                         ids=["two readings of a backslash", "a start at every letter"])
def test_a_cost_that_grows_faster_is_seen_on_a_short_text(pattern, text_of):
    tried = []

    def work(text):
        tried.append(len(text))
        re.search(pattern, text)

    with pytest.raises(AssertionError, match="times the length cost"):
        assert_linear(work, text_of)
    assert max(tried) < 5_000


def test_a_run_of_backslashes_has_one_reading():
    for n in (3, 40, 5_000):
        assert redact_secrets('password="' + "\\" * n) == 'password="***REDACTED***'
    assert redact_secrets('password="a\\\\" b') == 'password="***REDACTED***" b'
    assert redact_secrets('password="a\\\\\\" b') == 'password="***REDACTED***'
