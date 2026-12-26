"""How a typed name finds one entry, and how a figure is written."""

from types import SimpleNamespace

import pytest

from cogno_meter.reports import NameSearchFailed, count, find_by_name, money
from cogno_meter.reports._text import MAX_NAME, echo, one_line, text_of, whole
from cogno_meter.reports.figures import dust_free, spent

PEOPLE = [("p-1", "Rosa Prado"), ("p-2", "Ivo Lemos"), ("p-3", "Mina"), ("p-4", "Mina"), ("", "Nobody")]


def answer(outcome, chosen=None, options=()):
    return SimpleNamespace(outcome=outcome, chosen=chosen and SimpleNamespace(id=chosen),
                           options=[SimpleNamespace(id=i, label="made up", score=0.5) for i in options])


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
        find_by_name("Nobody", PEOPLE, lambda q, entries, said="": answer("sure", ""))


def test_the_search_gets_the_entries_and_the_words():
    seen = {}

    def search(query, entries, said=""):
        seen.update(query=query, entries=entries, said=said)
        return answer("sure", "p-1")

    assert find_by_name(" the baker ", PEOPLE, search, said="how much did the baker spend").id == "p-1"
    assert seen == {"query": "the baker", "entries": PEOPLE[:4], "said": "how much did the baker spend"}


def test_an_id_is_exact_and_neither_it_nor_a_blank_is_searched():
    assert find_by_name("p-2", PEOPLE, lambda *a, **k: 1 / 0).id == "p-2"
    assert find_by_name("  ", PEOPLE, lambda *a, **k: 1 / 0).outcome == "none"


def test_the_options_carry_the_registered_names_and_no_other():
    found = find_by_name("ro", PEOPLE, lambda q, e, said="": answer("ask", options=["p-1", "p-9", "p-1", "p-2"]))
    assert found.options == ("Rosa Prado", "Ivo Lemos")
    assert find_by_name("ro", PEOPLE, lambda q, e, said="": answer("none")).outcome == "none"


@pytest.mark.parametrize("reply", [None, answer("sure", "p-9"), answer("sure"), answer("ask"),
                                   answer("ask", options=["p-9"]), answer("SURE", "p-1"), "p-1",
                                   answer("maybe", "p-1", ["p-1"])],
                         ids=["none", "a stranger", "nobody", "no options", "strangers", "a new word", "a text",
                              "a guess"])
def test_an_answer_that_names_nobody_on_the_list_is_a_failure_and_not_a_no(reply):
    with pytest.raises(NameSearchFailed):
        find_by_name("rosa", PEOPLE, lambda q, e, said="": reply)


def test_a_search_that_fails_keeps_its_text_to_itself():
    def broken(query, entries, said=""):
        raise KeyError("Rosa Prado, +000 555 0100")

    with pytest.raises(NameSearchFailed) as failed:
        find_by_name("rosa", PEOPLE, broken)
    assert failed.value.error_class == "KeyError"
    assert str(failed.value) == "the name could not be looked up"
    assert failed.value.__cause__ is None and failed.value.__suppress_context__
    assert repr(find_by_name("Rosa Prado", PEOPLE)) == "Found(outcome='sure')"
    assert repr(find_by_name("Mina", PEOPLE)) == "Found(outcome='ask')"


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
