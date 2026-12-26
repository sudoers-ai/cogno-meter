"""Which cut and which window a message names, and which requests are about one person."""

import pytest

from cogno_meter.ledger import SPEND_GRANULARITIES
from cogno_meter.reports import (COST_WINDOWS, CUT_OF_DIMENSION, DISTRIBUTION_FRAMES, DISTRIBUTION_NOUNS,
                                 GRANULARITY_LEXICON, WINDOW_LEXICON, as_cut, as_window,
                                 cuts_after_a_frame, folded_words, granularity_from_text,
                                 is_person_cost_cut, window_from_text)


def test_the_tables_are_folded_and_name_only_what_exists():
    assert set(GRANULARITY_LEXICON) == set(SPEND_GRANULARITIES)
    assert set(DISTRIBUTION_NOUNS) < set(SPEND_GRANULARITIES)
    assert set(CUT_OF_DIMENSION.values()) <= set(SPEND_GRANULARITIES)
    assert set(WINDOW_LEXICON) <= set(COST_WINDOWS)
    for table in (GRANULARITY_LEXICON, WINDOW_LEXICON, DISTRIBUTION_NOUNS, {"": DISTRIBUTION_FRAMES}):
        for phrase in (p for phrases in table.values() for p in phrases):
            assert folded_words(phrase) == f" {phrase} "


@pytest.mark.parametrize("said, cut", [
    ("quanto gastei POR DIA?", "day"), ("custo por mês, por favor", "month"), ("cost per persona", "persona"),
    ("gasto por sessão", "session"), ("who spent the most in the group", "group_member"),
    ("como está distribuído pelas personas?", "persona"), ("dividido entre os modelos", "model"),
    ("split by the users", "user"), ("", None), ("quanto gastei?", None),
    ("por dia e por persona", None), ("o grupo de vendas pediu", None), ("distribuído por cidade", None),
    ("a conta diária", "day"), ("por diante", None)])
def test_a_message_that_names_one_cut_names_it(said, cut):
    assert granularity_from_text(said) == cut


@pytest.mark.parametrize("said, window", [("quanto gastei hj?", "today"), ("Ontem!", "yesterday"),
                                          ("nesta semana", "this_week"), ("this month", "this_month"),
                                          ("ontem e hoje", None), ("a semana", None), ("", None)])
def test_a_message_that_names_one_window_names_it(said, window):
    assert window_from_text(said) == window


def test_no_message_names_nothing():
    assert granularity_from_text(None) is None and window_from_text(None) is None


def test_a_noun_counts_only_after_its_frame():
    assert cuts_after_a_frame("dividido por persona e distribuído por dia") == {"persona", "day"}
    assert cuts_after_a_frame("persona dividido") == set()


@pytest.mark.parametrize("asked, cut", [("", ""), ("day", "day"), ("days", "day"), ("per_message", "message"),
                                        ("por mês", "month"), ("hour", "hour")])
def test_a_cut_written_another_way_is_read(asked, cut):
    assert as_cut(asked) == cut


@pytest.mark.parametrize("asked, window", [
    ("today", "today"), ("this month", "this_month"), ("this-week", "this_week"), ("hoje", "today"),
    ("last 45 days", "last_45_days"), ("last_1000_days", "last_1000_days"), ("ever", "ever")])
def test_a_window_written_another_way_is_read(asked, window):
    assert as_window(asked) == window


@pytest.mark.parametrize("request_", [
    {"granularity": "user"}, {"granularity": "group_member"}, {"granularity": "Message"},
    {"granularity": "users"}, {"said": "por usuário"}, {"by": "user"}, {"by": " Group_Member "},
    {"user_id": "rosa"}, {"person": "Rosa"}, {"dimension": "profile"}, {"dimension": "Acquisition"},
    {"dimension": "user"}, {"dimension": "contact"}, {"dimension": "turn"}],
    ids=lambda r: "-".join(f"{k}={v}" for k, v in r.items()))
def test_a_request_about_one_person_is_known(request_):
    assert is_person_cost_cut(**request_) is True


@pytest.mark.parametrize("request_", [
    {}, {"granularity": "day"}, {"granularity": "persona", "by": "model"}, {"dimension": "stage"},
    {"granularity": "group"}, {"user_id": "  ", "person": None}, {"dimension": "summary"},
    {"granularity": "user", "said": "por dia"}], ids=lambda r: "-".join(map(str, r)) or "nothing")
def test_a_request_about_the_company_is_not_one(request_):
    assert is_person_cost_cut(**request_) is False
