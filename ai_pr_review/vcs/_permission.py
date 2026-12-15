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


# --- Author verdict exception (opt-in) ---------------------------------------------------------
#
# The PR author cannot clear a finding on their own PR (GHSA-w78g-2cr2-mhpm). A repository with
# one maintainer can opt in to an exception through ``AI_AUTHOR_VERDICT_ROLE``. The setting is a
# minimum role. It never lets the author approve their own PR, because the approve step has its
# own author check.

AUTHOR_VERDICT_ROLES = ("none", "maintain", "admin")


def normalize_author_verdict_role(value: str) -> str:
    """The setting in canonical form. Anything that is not a known value is ``none`` (fail closed)."""
    cleaned = (value or "").strip().lower()
    return cleaned if cleaned in AUTHOR_VERDICT_ROLES else "none"


def fetch_role(client: _Client, owner: str, repo: str, login: str) -> tuple[str, str]:
    """The ``(permission, role_name)`` pair for *login* on ``owner/repo``, both lowercased.

    ``permission`` is the legacy base role. GitHub maps ``maintain`` to ``write`` there, so the
    ``maintain`` role shows only in ``role_name``. Returns ``("", "")`` when either value is
    unknown for any reason, and the caller treats that as no role.
    """
    if not is_valid_login(login):
        logger.warning("role check: refused a login that is not a valid GitHub login")
        return "", ""
    try:
        resp = client.request("GET", f"/repos/{owner}/{repo}/collaborators/{login}/permission")
    except httpx.HTTPError as exc:
        logger.warning("role check for %s failed: %s", login, type(exc).__name__)
        return "", ""
    if resp.status_code >= 400:
        logger.warning("role check for %s: HTTP %d", login, resp.status_code)
        return "", ""
    try:
        data = resp.json()
    except ValueError:
        logger.warning("role check for %s: the response is not JSON", login)
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    permission, role_name = data.get("permission"), data.get("role_name")
    return (
        permission.strip().lower() if isinstance(permission, str) else "",
        role_name.strip().lower() if isinstance(role_name, str) else "",
    )


def author_verdict_role_allows(setting: str, permission: str, role_name: str) -> bool:
    """True when the role meets the ``AI_AUTHOR_VERDICT_ROLE`` setting.

    ``admin`` needs the admin role. ``maintain`` needs the maintain or admin role. A custom
    role never meets either setting, even when it is based on a higher role, so the check
    fails closed. An unknown or empty value is no role.
    """
    setting = normalize_author_verdict_role(setting)
    if setting == "none":
        return False
    is_admin = permission == "admin" or role_name == "admin"
    if setting == "admin":
        return is_admin
    return is_admin or role_name == "maintain"
