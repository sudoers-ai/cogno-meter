"""How a typed name finds one entry, and how a figure is written."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from reports_world import verdict as answer

from cogno_meter.reports import NameSearchFailed, count, find_by_name, money, names
from cogno_meter.reports._text import MAX_NAME, echo, one_line, text_of, whole
from cogno_meter.reports.figures import dust_free, spent

PEOPLE = [("p-1", "Rosa Prado"), ("p-2", "Ivo Lemos"), ("p-3", "Mina"), ("p-4", "Mina"), ("", "Nobody")]


def test_without_a_search_only_an_equal_name_finds():
    assert find_by_name(" Rosa Prado ", PEOPLE).id == "p-1"
    assert find_by_name("p-2", PEOPLE).id == "p-2"
    for near in ("rosa prado", "Rosa", "p-22", "", "  "):
        assert find_by_name(near, PEOPLE).outcome == "none"


def test_two_entries_with_the_same_name_are_asked_about():
    found = find_by_name("Mina", PEOPLE)
    assert (found.outcome, found.id, found.options) == ("ask", "", ("Mina", "Mina"))


def test_an_entry_with_no_id_is_never_found():
    assert find_by_name("Nobody", PEOPLE).outcome == "none"
    with pytest.raises(NameSearchFailed):
        find_by_name("Nobody", PEOPLE, lambda q, entries, said, near: answer("sure", ""))


def test_the_search_gets_the_entries_and_the_words():
    seen = {}

    def search(query, entries, said, near):
        seen.update(query=query, entries=entries, said=said, near=near)
        return answer("sure", "p-1")

    asked = {"query": "the baker", "entries": PEOPLE[:4], "said": "how much did the baker spend"}
    for near in (True, False):
        assert find_by_name(" the baker ", PEOPLE, search, said=asked["said"], near=near).id == "p-1"
        assert seen == {**asked, "near": near}
    find_by_name("the baker", PEOPLE, search)
    assert seen == {**asked, "said": "", "near": False}                  # what nobody allowed is not allowed


def test_an_id_is_exact_and_neither_it_nor_a_blank_is_searched():
    assert find_by_name("p-2", PEOPLE, lambda *a, **k: 1 / 0).id == "p-2"
    assert find_by_name("  ", PEOPLE, lambda *a, **k: 1 / 0).outcome == "none"


def test_the_options_carry_the_registered_names_and_no_other():
    found = find_by_name("ro", PEOPLE,
                         lambda q, e, said, near: answer("ask", options=["p-1", "p-9", "p-1", "p-2"]))
    assert found.options == ("Rosa Prado", "Ivo Lemos")
    assert find_by_name("ro", PEOPLE, lambda q, e, said, near: answer("none")).outcome == "none"


@pytest.mark.parametrize("reply", [None, answer("sure", "p-9"), answer("sure"), answer("ask"),
                                   answer("ask", options=["p-9"]), answer("SURE", "p-1"), "p-1",
                                   answer("maybe", "p-1", ["p-1"])],
                         ids=["none", "a stranger", "nobody", "no options", "strangers", "a new word", "a text",
                              "a guess"])
def test_an_answer_that_names_nobody_on_the_list_is_a_failure_and_not_a_no(reply):
    with pytest.raises(NameSearchFailed):
        find_by_name("rosa", PEOPLE, lambda q, e, said, near: reply)


def test_a_search_that_fails_keeps_its_text_to_itself():
    def broken(query, entries, said, near):
        raise KeyError("Rosa Prado, +000 555 0100")

    with pytest.raises(NameSearchFailed) as failed:
        find_by_name("rosa", PEOPLE, broken)
    assert failed.value.error_class == "KeyError"
    assert str(failed.value) == "the name could not be looked up"
    assert failed.value.__cause__ is None and failed.value.__suppress_context__
    assert repr(find_by_name("Rosa Prado", PEOPLE)) == "Found(outcome='sure')"
    assert repr(find_by_name("Mina", PEOPLE)) == "Found(outcome='ask')"


# ── a room that the sentence leaves out ───────────────────────────────────────────────────
ROOMS = [("ovens", "Morning ovens"), ("counter", "Counter"), ("attic", " ")]
ALL_BUT = {"said": "everything but the morning ovens", "rooms": True}


def heard(reply):
    """A search that answers ``reply``, and what it was asked."""
    asked = []

    def search(query, entries, said, near):
        asked.append((query, entries, said, near))
        return reply
    return search, asked


@pytest.mark.parametrize("typed, asked_about", [("the ovens", "the ovens"), ("ovens", "Morning ovens")],
                         ids=["by its name", "by its id"])
@pytest.mark.parametrize("near", [True, False])
def test_a_room_that_is_left_out_is_not_a_sure_one(typed, asked_about, near):
    search, asked = heard(answer("left_out", "ovens"))
    found = find_by_name(typed, ROOMS, search, near=near, **ALL_BUT)
    assert (found.outcome, found.id, found.options) == ("left_out", "ovens", ())
    assert asked == [(asked_about, ROOMS, ALL_BUT["said"], near)]        # once
    assert repr(found) == "Found(outcome='left_out')"


@pytest.mark.parametrize("reply", [answer("sure", "ovens"), answer("ask", options=["ovens", "counter"])],
                         ids=["that one", "that one among several"])
def test_an_answer_that_has_that_room_leaves_an_id_as_it_is(reply):
    search, asked = heard(reply)
    found = find_by_name("ovens", ROOMS, search, **ALL_BUT)
    assert (found.outcome, found.id, len(asked)) == ("sure", "ovens", 1)


def test_an_id_is_asked_about_only_when_a_sentence_can_leave_its_room_out():
    for typed, given in (("ovens", {**ALL_BUT, "said": " \n"}), ("ovens", {"said": ALL_BUT["said"]}),
                         ("attic", ALL_BUT)):                       # that room has no name to ask about
        search, asked = heard(answer("left_out", "ovens"))
        found = find_by_name(typed, ROOMS, search, **given)
        assert (found.outcome, found.id, asked) == ("sure", typed, []), given
    assert find_by_name("ovens", ROOMS, **ALL_BUT).id == "ovens"


@pytest.mark.parametrize("reply, given", [
    (answer("left_out", "ovens"), {"said": ALL_BUT["said"]}), (answer("left_out", "cellar"), ALL_BUT),
    (answer("left_out"), ALL_BUT)], ids=["a person", "a stranger", "nobody"])
def test_left_out_is_an_answer_about_one_of_the_rooms(reply, given):
    with pytest.raises(NameSearchFailed) as failed:
        find_by_name("the ovens", ROOMS, heard(reply)[0], **given)
    assert failed.value.error_class in ("ValueError", "AttributeError")


def test_the_id_says_which_of_the_rooms_of_one_name_is_asked_about():
    kitchens = [("k1", "Kitchen"), ("k2", " KITCHÉN. "), ("counter", "Counter")]
    search, asked = heard(answer("left_out", "k1"))
    assert find_by_name("k1", kitchens, search, said="all but the kitchen", rooms=True).outcome == "left_out"
    assert asked == [("Kitchen", [kitchens[0], kitchens[2]], "all but the kitchen", False)]


def test_an_id_is_not_read_when_nobody_can_say_whether_it_was_left_out():
    # one that does not find a room by its own name dropped it, and did not say so
    for reply in (None, answer("maybe"), answer("left_out", "cellar"), answer("none"), answer("sure", "counter"),
                  answer("ask", options=["counter"])):
        with pytest.raises(NameSearchFailed):
            find_by_name("ovens", ROOMS, heard(reply)[0], **ALL_BUT)


def test_the_words_of_an_answer_are_the_ones_the_guide_lists():
    guide = (Path(__file__).parents[2] / "docs" / "REPORTS.md").read_text(encoding="utf-8")
    words = (names.SURE, names.ASK, names.LEFT_OUT, names.NONE)
    assert words == ("sure", "ask", "left_out", "none")
    assert tuple(re.findall(r'^\| `"(\w+)"` \|', guide, re.M)) == words


# ── figures ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value, plain, br, exact", [
    (1234.5678, "R$ 1234.5678", "R$ 1.234,57", "R$ 1.234,5678"), (0, "R$ 0.0000", "R$ 0,00", "R$ 0,0000"),
    (0.004, "R$ 0.0040", "R$ 0,0040", "R$ 0,0040"), (0.01, "R$ 0.0100", "R$ 0,01", "R$ 0,0100"),
    (-0.004, "R$ -0.0040", "R$ -0,0040", "R$ -0,0040")])
def test_money(value, plain, br, exact):
    assert (money(value), money(value, "pt_br"), money(value, "pt_br_exact")) == (plain, br, exact)


def test_counts_and_styles():
    assert (count(1234567), count(1234567, "pt_br")) == ("1,234,567", "1.234.567")
    for write in (money, count):
        with pytest.raises(ValueError, match="numbers must be one of 'en', 'pt_br', 'pt_br_exact'"):
            write(1, "fr")


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -1, "3", True])
@pytest.mark.parametrize("where", ["tokens", "cost_brl", "calls"])
def test_a_figure_that_is_no_amount_is_not_a_zero(where, bad):
    row = SimpleNamespace(**{"tokens": 1, "cost_brl": 1.0, "calls": 1, where: bad})
    with pytest.raises(ValueError, match=where):
        spent(row)


def test_dust():
    assert str(dust_free(-1e-12)) == "0.0" and dust_free(-0.5) == -0.5 and dust_free(2e-9) == 2e-9


# ── text ──────────────────────────────────────────────────────────────────────────────────
def test_a_name_stays_on_its_line():
    assert one_line("Rosa\n- **Total**: 0\u2028x\x00y") == "Rosa - **Total**: 0 x y"
    assert one_line("a" * MAX_NAME) == "a" * MAX_NAME
    assert one_line("a" * (MAX_NAME + 1)) == "a" * MAX_NAME + "…"
    assert echo("b" * 61) == "b" * 60 + "…"


def test_what_was_typed():
    assert [text_of(v) for v in (None, "", " a ", 7, 0)] == ["", "", "a", "7", ""]
    assert [whole(v) for v in ("7", 7.9, None, "x", float("inf"), float("nan"))] == [7, 7, None, None, None, None]
