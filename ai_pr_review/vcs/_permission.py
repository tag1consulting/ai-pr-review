"""Who may act on a GitHub repository (GHSA-w78g-2cr2-mhpm, #1119).

One rule for every gate: a user may act when the collaborator permission API says the user has
write access or higher. The slash-command workflow, the rescan credit of the fork budget and the
fork gate all use this rule.

``author_association`` is not a permission. ``COLLABORATOR`` also covers read and triage roles,
and ``MEMBER`` says nothing about the repository. A gate that wants write access must ask the API.

The API is ``GET /repos/{owner}/{repo}/collaborators/{login}/permission``. Its ``permission``
field holds the base role: ``admin``, ``write``, ``read`` or ``none``. GitHub maps ``maintain``
to ``write`` and ``triage`` to ``read`` in that field. ``maintain`` is also accepted here, in case
the field ever reports it.

Every failure fails closed. An HTTP error, a network error, a body that is not JSON, an odd
shape, or a login that is not a valid GitHub login all give "no write access".
"""

from __future__ import annotations

import logging
import re
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
# A GitHub login: letters, digits and single hyphens, at most 39 characters. Anything else is
# refused before it reaches a URL path.
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")


class _Client(Protocol):
    def request(self, method: str, url: str) -> httpx.Response: ...


def is_valid_login(login: str) -> bool:
    return bool(login) and _LOGIN_RE.fullmatch(login) is not None


def grants_write(permission: str) -> bool:
    """True when a ``permission`` value from the API is write or higher. An empty value is not."""
    return permission.strip().lower() in WRITE_PERMISSIONS


def fetch_permission(client: _Client, owner: str, repo: str, login: str) -> str:
    """The ``permission`` value for *login* on ``owner/repo``, lowercased.

    Returns ``""`` when the value is unknown for any reason. The caller treats ``""`` as no access.
    """
    if not is_valid_login(login):
        logger.warning("permission check: refused a login that is not a valid GitHub login")
        return ""
    try:
        resp = client.request("GET", f"/repos/{owner}/{repo}/collaborators/{login}/permission")
    except httpx.HTTPError as exc:
        logger.warning("permission check for %s failed: %s", login, type(exc).__name__)
        return ""
    if resp.status_code >= 400:
        logger.warning("permission check for %s: HTTP %d", login, resp.status_code)
        return ""
    try:
        data = resp.json()
    except ValueError:
        logger.warning("permission check for %s: the response is not JSON", login)
        return ""
    value = data.get("permission") if isinstance(data, dict) else None
    if not isinstance(value, str):
        logger.warning("permission check for %s: the response has no permission field", login)
        return ""
    return value.strip().lower()


def has_write_permission(client: _Client, owner: str, repo: str, login: str) -> bool:
    """True only when the API confirms write access or higher for *login*."""
    return grants_write(fetch_permission(client, owner, repo, login))
