"""
cogno_meter.reports.redact — secrets out of a text that is about to be shown.

A net, and not a promise: it masks what a key introduces (``api_key=…``, ``"password": "…"``, ``API Key: …``),
in JSON and in JSON written inside JSON, the password of an address (``postgresql://user:…@host``), a bearer
token and a PEM block. A secret that nothing introduces is not recognised.

When in doubt it masks more: a value goes to the end of its line unless a quote opens it and the same quote
closes it. A carriage return in the middle of a line does not end it, and a key inside a value has a value of
its own.

Each key, address and bearer token is looked for in the text as it came, and what they hide is put together at
the end. So nothing that one of them hides can keep another from being found.

What it costs is in proportion to the length of the text, whatever the text: the end of a line is looked for
once, and the search for the quote that closes a value stops at the next one that opens the same way.
"""

from __future__ import annotations

import re
from typing import Iterator

_MASK = "***REDACTED***"
# Longer spellings first, so that each is tried before its own prefix. "senha" is a password in Portuguese.
_SECRET_KEYS = (r"aws[\s_-]?secret[\s_-]?access[\s_-]?key|access[\s_-]?key|api[\s_-]?key|secret[\s_-]?key|"
                r"private[\s_-]?key|auth_token|authorization|password|passwd|pwd|secret|token|senha|"
                r"bearer|jwt")
# A key, the quote that may close it, and what separates it from a value.
_KEY = re.compile(rf"(?i)(?:{_SECRET_KEYS})(?P<slashes>\\*)(?P<quote>['\"]?)\s*[:=]\s*(?=\S)")
_OPENING = re.compile(r"(\\*)(['\"])")
#: How many backslashes stand before a quote of JSON, and of JSON inside JSON up to three times.
_DEPTHS = (0, 1, 3, 7)
_STEP = re.compile(r"\\+|['\"\n]")
# What was quoted is itself a key when this follows it, and its value is still to come.
_SEPARATOR = re.compile(r"[^\S\r\n]*[:=]")
_REST_OF_LINE = re.compile(r"(?:[^\r\n]|\r(?!\n|\Z))*")
# What stands before the password of an address. A port and a path are no password.
_USER = re.compile(r"://[^\s/:@\"'\[]*:(?!\d{1,5}[/?#])")
# An address ends at a space, or at a quote that closes something.
_END_OF_ADDRESS = re.compile(r"\s|['\"](?=[\s,:;}\])>]|$)")
# At least eight characters, with a digit or a symbol among them: "the bearer of bad news" stays as it is. The
# token is only looked at, because it may end in the word that introduces another.
_BEARER = re.compile(
    r"(?i)\bbearer(?=(?P<token>\s+(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{8,}))")
# Whole, across real line breaks. One that never ends is masked to the end of the text.
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]{1,40}-----.*?(?:-----END [A-Z0-9 ]{1,40}-----|\Z)", re.DOTALL)


def _closing(text: str, at: int, slashes: int, quote: str) -> "tuple[int, int] | None":
    """Where the quote that closes a value starts and ends, its ``slashes`` included, or ``None``.

    ``at`` is where the value begins, after a quote with ``slashes`` backslashes before it. Each backslash of
    the value is written ``2 * slashes + 2`` times at that depth, and a quote of its own has more before it
    than one that closes. No value goes past the end of its line."""
    run_from = run_to = at
    for step in _STEP.finditer(text, at):
        found = step.group()
        if found == "\n":
            return None
        if found[0] == "\\":
            run_from, run_to = step.span()
        elif found == quote:
            before = run_to - run_from if run_to == step.start() else 0
            if before % (2 * slashes + 2) == slashes:
                return step.start() - slashes, step.end()
    return None


def _end_of_line(text: str, at: int) -> int:
    rest = _REST_OF_LINE.match(text, at)
    return rest.end() if rest is not None else len(text)


def _values(text: str) -> "Iterator[tuple[int, int]]":
    """Where the value of each key starts and ends. A key inside the value of another one has its own."""
    line_ends = -1
    for key in _KEY.finditer(text):
        at, slashes, closing = key.end(), len(key["slashes"]), None
        opening = _OPENING.match(text, at)
        if (opening is not None and len(opening[1]) == slashes and slashes in _DEPTHS
                and (key["quote"] or not slashes)):
            at = opening.end()
            closing = _closing(text, at, slashes, opening[2])
        elif opening is not None and not opening[1]:
            at = opening.end()
        if closing is not None and _SEPARATOR.match(text, closing[1]) is None:
            yield at, closing[0]
        else:
            line_ends = line_ends if line_ends >= at else _end_of_line(text, at)
            yield at, line_ends


def _passwords(text: str) -> "Iterator[tuple[int, int]]":
    """Where the password of each address starts and ends, up to the last ``@`` of the address."""
    at = 0
    while (user := _USER.search(text, at)) is not None:
        stop = _END_OF_ADDRESS.search(text, user.end())
        end = len(text) if stop is None else stop.start()
        host = text.rfind("@", user.end(), end)
        if host >= 0:
            yield user.end(), host
        at = end                                           # no other address of this word has a password


def _hidden(text: str) -> "list[tuple[int, int]]":
    """The stretches of ``text`` that are masked, in order and apart from each other.

    One that begins inside another and ends past it takes the rest of its line. A bearer token on the line
    after its word does: it is still the value of the key before the word."""
    found = [*_values(text), *_passwords(text), *(token.span("token") for token in _BEARER.finditer(text))]
    apart: "list[tuple[int, int]]" = []
    for start, end in sorted(found):
        if not apart or start > apart[-1][1]:
            apart.append((start, end))
        elif end > apart[-1][1]:
            apart[-1] = apart[-1][0], _end_of_line(text, end)
    return apart


def redact_secrets(text: str) -> str:
    """``text`` with the secrets it introduces masked."""
    text = _PEM.sub("***REDACTED PEM BLOCK***", text or "")
    parts, at = [], 0
    for start, end in _hidden(text):
        # Only a bearer token follows a letter, and the blanks between the two went with it.
        parts += [text[at:start], " " if text[start - 1:start].isalpha() else "", _MASK]
        at = end
    return "".join(parts) + text[at:]
