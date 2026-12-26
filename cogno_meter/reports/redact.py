"""
cogno_meter.reports.redact — secrets out of a text that is about to be shown.

A net, and not a promise: it masks what a key introduces (``api_key=…``, ``"password": "…"``), a bearer
token and a PEM block. A secret that nothing introduces is not recognised. When in doubt it masks more: an
unquoted value goes to the end of its line, and a quote that is never closed too.
"""

from __future__ import annotations

import re

# Longer spellings first, so that each is tried before its own prefix.
_SECRET_KEYS = (r"aws[_-]?secret[_-]?access[_-]?key|access[_-]?key|api[_-]?key|secret[_-]?key|"
                r"private[_-]?key|auth_token|authorization|password|passwd|pwd|secret|token|"
                r"bearer|jwt")
# The key may sit inside JSON quotes. Inside a quoted value a backslash and what follows it are ONE step and
# never two: read either way, a run of backslashes would have as many readings as a number has sums, and
# the search would try them all.
_KEY_AND_VALUE = re.compile(
    rf"(?i)(?P<key>{_SECRET_KEYS})"
    r"(?P<sep>['\"]?\s*[:=]\s*)"
    r"(?:(?P<q>['\"])(?:\\.|(?!(?P=q))[^\\\n])*(?P=q)"
    r"|(?P<open>['\"])[^\r\n]*"
    r"|[^\s'\"][^\r\n]*)")
# At least eight characters, with a digit or a symbol among them: "the bearer of bad news" stays as it is.
_BEARER = re.compile(
    r"(?i)\b(?P<word>bearer)\s+(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{8,}")
# Whole, across real line breaks. One that never ends is masked to the end of the text.
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]{1,40}-----.*?(?:-----END [A-Z0-9 ]{1,40}-----|\Z)", re.DOTALL)


def _masked(m: "re.Match[str]") -> str:
    before, after = m.group("q") or m.group("open") or "", m.group("q") or ""
    return f"{m.group('key')}{m.group('sep')}{before}***REDACTED***{after}"


def redact_secrets(text: str) -> str:
    """``text`` with the secrets it introduces masked."""
    text = _PEM.sub("***REDACTED PEM BLOCK***", text or "")
    return _BEARER.sub(lambda m: f"{m.group('word')} ***REDACTED***", _KEY_AND_VALUE.sub(_masked, text))
