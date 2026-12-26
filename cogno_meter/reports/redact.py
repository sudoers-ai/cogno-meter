"""
cogno_meter.reports.redact — secrets out of a text that is about to be shown.

A net, and not a promise: it masks what a key introduces (``api_key=…``, ``"password": "…"``, ``API Key: …``),
in JSON and in JSON written inside JSON, the password of an address (``postgresql://user:…@host``), a bearer
token and a PEM block. A secret that nothing introduces is not recognised.

When in doubt it masks more: a value with no clear end goes to the end of its line. A number, a boolean or a
null under a quoted key has one, and what comes after it stays.

What it costs is in proportion to the length of the text, whatever the text: each value is walked once, from
where it opens, and the search for the next one starts where it ended.
"""

from __future__ import annotations

import re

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
_REST_OF_LINE = re.compile(r"[^\r\n]*")
# A value of JSON that is no text, when what follows it is JSON too.
_SCALAR = re.compile(r"(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null|True|False|None)"
                     r"(?=\s*(?:[}\]]|,\s*\\*['\"]))")
# What stands before the password of an address. A port and a path are no password.
_USER = re.compile(r"://[^\s/:@\"'\[]*:(?!\d{1,5}[/?#])")
# An address ends at a space, or at a quote that closes something.
_END_OF_ADDRESS = re.compile(r"\s|['\"](?=[\s,:;}\])>]|$)")
# At least eight characters, with a digit or a symbol among them: "the bearer of bad news" stays as it is.
_BEARER = re.compile(
    r"(?i)\b(?P<word>bearer)(?P<gap>\s+)(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])(?P<token>[A-Za-z0-9._~+/=-]{8,})")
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


def _masked_value(text: str, at: int, slashes: int, quoted: bool) -> "tuple[str, int]":
    """What is shown of the value at ``at``, and where the text goes on. ``slashes`` stand before the quote
    of its key, when that is ``quoted``."""
    opening, seen = _OPENING.match(text, at), at
    if opening is not None and len(opening[1]) == slashes and slashes in _DEPTHS and (quoted or not slashes):
        closing = _closing(text, opening.end(), slashes, opening[2])
        if closing is not None:
            seen = closing[1]
            if _SEPARATOR.match(text, seen) is None:
                return f"{opening[0]}{_MASK}{text[closing[0]:seen]}", seen
        shown = f"{opening[0]}{_MASK}"
    else:
        scalar = _SCALAR.match(text, at) if quoted else None
        if scalar is not None:
            return _MASK, scalar.end()
        shown = f"{opening[2]}{_MASK}" if opening is not None and not opening[1] else _MASK
    rest = _REST_OF_LINE.match(text, seen)
    return shown, rest.end() if rest is not None else len(text)


def _without_values(text: str) -> str:
    """``text`` with what each key introduces masked."""
    parts, at = [], 0
    while (key := _KEY.search(text, at)) is not None:
        shown, end = _masked_value(text, key.end(), len(key["slashes"]), bool(key["quote"]))
        parts += [text[at:key.end()], shown]
        at = end
    return "".join(parts) + text[at:]


def _without_passwords(text: str) -> str:
    """``text`` with the password of each address masked, up to the last ``@`` of the address."""
    parts, at = [], 0
    while (user := _USER.search(text, at)) is not None:
        stop = _END_OF_ADDRESS.search(text, user.end())
        end = len(text) if stop is None else stop.start()
        host = text.rfind("@", user.end(), end)
        if host < 0:                                       # nor has any other address of this word
            parts.append(text[at:end])
            at = end
        else:
            parts += [text[at:user.end()], _MASK]
            at = host
    return "".join(parts) + text[at:]


def _beside_its_word(found: "re.Match[str]") -> str:
    """A bearer token from the line after its word, brought up to it: a key masks the rest of its own line."""
    return f"{found['word']} {found['token']}" if "\n" in found["gap"] or "\r" in found["gap"] else found[0]


def redact_secrets(text: str) -> str:
    """``text`` with the secrets it introduces masked."""
    text = _BEARER.sub(_beside_its_word, _PEM.sub("***REDACTED PEM BLOCK***", text or ""))
    text = _without_passwords(_without_values(text))
    return _BEARER.sub(lambda m: f"{m.group('word')} {_MASK}", text)
