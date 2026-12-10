"""Redact git credential material from text before it goes to a model.

A checkout can keep a credential in ``.git/config``. Text from the workspace can
carry that value into a prompt. ``redact_credentials`` replaces these forms with
``<secret-redacted>``:

* the value of an ``extraheader`` setting
* the token after ``Authorization: basic``, ``bearer`` or ``token``
* a base64 blob that decodes to ``user:secret`` (the basic-auth form)
* the ``user:secret`` part of a URL such as ``https://user:secret@host``
* a token used as the whole user name, such as ``https://ghp_...@host``

The function is pure and idempotent. The same input always gives the same
output, so prompt caching still works.
"""

from __future__ import annotations

import base64
import binascii
import re

REDACTED = "<secret-redacted>"

# The value of a git ``extraheader`` setting, in config-file or ``git config -l`` form.
_EXTRAHEADER = re.compile(r"(?i)(\bextraheader\s*=\s*)[^\r\n]*\S")
# An HTTP authorization header value. A ``${VAR}`` placeholder does not match.
_AUTH_HEADER = re.compile(r"(?i)(\bauthorization\s*:\s*(?:basic|bearer|token)\s+)[A-Za-z0-9+/=._~-]{8,}")
# Credentials in the userinfo part of a URL. A user name alone is kept.
# Either side of the colon may be empty (``https://TOKEN:@host``,
# ``https://:TOKEN@host``), but not both. The scheme is at most 32 characters,
# so input such as ``a.a.a.`` does not make the scan quadratic.
_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,31}://)(?:[^/\s:@]+:[^/\s@]*|:[^/\s@]+)@")
# A token used as the whole user name, with no password: ``https://TOKEN@host``. A
# known token prefix or a long user name counts. The token body takes any character
# a user name can hold, so ``.``, ``~`` or ``%`` cannot keep one out. A short user
# name is kept.
_URL_TOKEN_USER = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]{0,31}://)"
    r"((?:gh[pousr]_|github_pat_|glpat-|xox[abp]-)[^/\s:@]{8,}|[^/\s:@]{32,})@"
)
# A base64 candidate. Long blobs (images, archives) are skipped, as a credential is short.
_B64 = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{16,512}={0,2}(?![A-Za-z0-9+/=])")
# What a basic-auth blob decodes to: a user name, a colon and a secret of 8 or more characters.
_BASIC_PAIR = re.compile(r"[\w.@+-]{1,128}:[!-~]{8,}")


def _redact_b64(match: re.Match[str]) -> str:
    blob = match.group(0)
    if len(blob) % 4:
        return blob
    try:
        decoded = base64.b64decode(blob, validate=True).decode("ascii")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return blob
    return REDACTED if _BASIC_PAIR.fullmatch(decoded) else blob


def redact_credentials(text: str) -> str:
    """Return *text* with git credential material replaced by ``<secret-redacted>``."""
    if not text:
        return text
    text = _EXTRAHEADER.sub(lambda m: m.group(1) + REDACTED, text)
    text = _AUTH_HEADER.sub(lambda m: m.group(1) + REDACTED, text)
    text = _URL_USERINFO.sub(lambda m: m.group(1) + REDACTED + "@", text)
    text = _URL_TOKEN_USER.sub(lambda m: m.group(1) + REDACTED + "@", text)
    return _B64.sub(_redact_b64, text)
