"""The mask against a plainer one, over texts made of the pieces that break a mask.

The plain one is three patterns, one after another, with no JSON inside JSON and no addresses. Whatever it
hides, :func:`redact_secrets` hides too, character by character."""

import random
import re

import pytest

from cogno_meter.reports.redact import _MASK, _hidden, redact_secrets

KEY = (r"(?:aws[_-]?secret[_-]?access[_-]?key|access[_-]?key|api[_-]?key|secret[_-]?key|private[_-]?key|auth_token|"
       r"authorization|password|passwd|pwd|secret|token|bearer|jwt)")
# After a quote: up to the first one that no backslash escapes, else up to the last one of the line, else to the
# end of the line. With no quote: to the end of the line. Here a carriage return ends a line, but not a quote.
VALUE = (r"(?P<quote>['\"])(?:(?:\\[^\n]|(?!(?P=quote))[^\\\n])*(?=(?P=quote))|[^\n]*(?=(?P=quote))|[^\r\n]*)"
         r"|[^\s'\"][^\r\n]*")
PLAIN = re.compile(rf"(?i)(?P<key>{KEY}['\"]?\s*[:=]\s*)(?P<value>{VALUE})")
TOKEN = "A-Za-z0-9._~+/=-"
BEARER = re.compile(rf"(?i)(?P<key>\bbearer\s+(?=[{TOKEN}]*[0-9._~+/=-]))(?P<value>[{TOKEN}]{{8,}})")

PIECES = (
    "password", "token", "api_key", "secret", "authorization", "Bearer", "bearer ", "bearer\n",  # keys
    "access key", "senha", "JWT",
    "=", "=", ":", ":", ",", "{", "}", "x://u:", "@h",                                         # what is around them
    '"', '"', "'", "'", '\\"', '\\"', "\\'", "\\", "\\\\", '\\\\\\"',                          # quotes and backslashes
    "\n", "\r", "\r\n", "\t", " ", "  ", "\u2028", "\x85",                                    # the ends of a line
    "zq7-Xk9mPl2Q", "abc", "x1", "5", "null", "é")                                            # values
SEEDS = range(12)
TEXTS_OF_A_SEED = 25_000


def filled(found):
    """What was found, with a star for each character of its value, so that every other one stays in its place."""
    quote = found.groupdict().get("quote") or ""
    return found["key"] + quote + "*" * (len(found["value"]) - len(quote))


def plainly_masked(text):
    return BEARER.sub(filled, PLAIN.sub(filled, text))


def masked(text):
    parts, at = [], 0
    for start, end in _hidden(text):
        parts += [text[at:start], "*" * (end - start)]
        at = end
    return "".join(parts) + text[at:]


def shown_by_the_mask_alone(text):
    """The places of the characters the plain mask hides and this one does not."""
    plain = plainly_masked(text)
    if plain == text:
        return []
    ours = masked(text)
    assert len(plain) == len(ours) == len(text)
    return [at for at, (one, other) in enumerate(zip(plain, ours)) if one == "*" != other]


def texts(seed, how_many):
    pick = random.Random(seed)
    for _ in range(how_many):
        yield "".join(pick.choices(PIECES, k=pick.randint(2, 18)))


@pytest.mark.parametrize("seed", SEEDS)
def test_whatever_the_plain_mask_hides_is_hidden(seed):
    hiding = 0
    for text in texts(seed, TEXTS_OF_A_SEED):
        assert not shown_by_the_mask_alone(text), text
        hiding += plainly_masked(text) != text
    assert hiding > TEXTS_OF_A_SEED // 10


def test_what_is_shown_is_what_is_not_hidden():
    for text in texts(len(SEEDS), 5_000):
        shown = redact_secrets(text).replace(_MASK, "")
        assert "".join(shown.split()) == "".join(masked(text).replace("*", "").split())
        assert redact_secrets(redact_secrets(text)) == redact_secrets(text)


@pytest.mark.parametrize("text, plain", [
    ('token="a\\"b" c', 'token="****" c'), ('token="a\\" c', 'token="**" c'), ("token='a\rb\nc", "token='*\rb\nc"),
    ("token=a b\rc", "token=***\rc"), ("a bearer x-123456, b", "a bearer ********, b"), ("a token b", "a token b")],
    ids=["an escaped quote", "only an escaped quote", "no end", "no quote", "a bearer", "no secret"])
def test_the_plain_mask(text, plain):
    assert plainly_masked(text) == plain
    assert not shown_by_the_mask_alone(text)
