"""How the cost of a text grows with its length. No number of seconds is written down: a cost is compared
with that of a shorter text, on the same machine, a moment before."""

import sys
import time

#: From 8 characters to 16,384, each twice the one before.
SIZES = tuple(2 ** n for n in range(3, 15))
#: How many times its share a text may cost. Twice the length is twice the share; a cost that grows with the
#: square of the length passes this within a few hundred characters.
ROOM = 4


def cost(work, text):
    """The processor time of ``work(text)``, the least of five runs."""
    spent = []
    for _ in range(5):
        start = time.process_time_ns()
        work(text)
        spent.append(time.process_time_ns() - start)
    return max(1, min(spent))


def steps(work, text):
    """How many functions ``work(text)`` calls, those written in C among them. It sees a walk that starts again
    at every key, and not the time inside one search of a pattern: :func:`assert_linear` is for that."""
    calls = 0

    def seen(frame, event, arg):
        nonlocal calls
        calls += event in ("call", "c_call")

    before = sys.getprofile()
    sys.setprofile(seen)
    try:
        work(text)
    finally:
        sys.setprofile(before)
    return calls


def assert_linear(work, text_of):
    """``work(text_of(n))`` costs in proportion to ``n``.

    The sizes go up one by one and the first that costs too much fails, before a longer one is tried. So a
    cost that doubles with each character is seen on a short text, and the test fails instead of hanging."""
    first = cost(work, text_of(SIZES[0]))
    for size in SIZES[1:]:
        times = cost(work, text_of(size)) / first
        assert times <= ROOM * size / SIZES[0], (
            f"{size // SIZES[0]} times the length cost {times:.0f} times as much")
