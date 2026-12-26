"""Whose figures a role may see: only what the check says clearly opens anything."""

import pytest

from cogno_meter.reports import Reach, reach_of_roles, read_reach
from cogno_meter.reports.access import is_allowed


def test_a_role_reaches_what_its_set_says():
    reach_of = reach_of_roles(everyone={"owner", "auditor"}, own={"clerk"})
    assert [reach_of(r) for r in ("owner", "auditor", "clerk")] == [Reach.EVERYONE, Reach.EVERYONE, Reach.OWN]


@pytest.mark.parametrize("role", ["", " ", "Owner", "owner ", "guest", "everyone", "own"])
def test_a_role_that_is_not_in_a_set_reaches_nothing(role):
    assert reach_of_roles(everyone={"owner"}, own={"clerk"})(role) is Reach.NOTHING
    assert reach_of_roles(everyone=())(role) is Reach.NOTHING


@pytest.mark.parametrize("everyone, own", [({"owner"}, {"owner"}), ({""}, ()), ((), {" "}), ("owner", ()),
                                           ({"owner"}, "clerk"), ({1}, ()), (None, ())],
                         ids=["in both", "blank", "blank own", "a text", "own is a text", "a number", "none"])
def test_sets_that_would_open_by_mistake_do_not_build(everyone, own):
    with pytest.raises((ValueError, TypeError)):
        reach_of_roles(everyone=everyone, own=own)


@pytest.mark.parametrize("answer", [None, True, 1, "everyone", "EVERYONE", "own", Reach],
                         ids=["none", "true", "one", "value", "name", "own", "the class"])
def test_an_answer_that_is_not_a_reach_refuses(answer):
    assert read_reach(lambda role: answer, "owner") is Reach.NOTHING


def test_no_check_a_check_that_fails_and_a_role_that_is_no_text_refuse():
    def broken(role):
        raise RuntimeError("no")

    assert read_reach(None, "owner") is Reach.NOTHING
    assert read_reach(broken, "owner") is Reach.NOTHING
    for role in (None, 1, ["owner"], b"owner"):
        assert read_reach(lambda _: Reach.EVERYONE, role) is Reach.NOTHING
    assert read_reach(lambda _: Reach.OWN, "clerk") is Reach.OWN


def test_only_the_literal_true_allows():
    def broken(role):
        raise RuntimeError("no")

    assert is_allowed(lambda role: role == "owner", "owner") is True
    for check, role in ((None, "owner"), (broken, "owner"), (lambda role: True, None)):
        assert is_allowed(check, role) is False
    for answer in (1, "yes", object, [True], Reach.EVERYONE, None, False):
        assert is_allowed(lambda role, answer=answer: answer, "owner") is False
