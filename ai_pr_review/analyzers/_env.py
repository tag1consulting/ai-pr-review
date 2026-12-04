"""Allowlist-only environment for every analyzer, git and rg subprocess.

The engine process holds the LLM keys and ``GH_TOKEN``. A subprocess that
inherits them can leak them, and several analyzers run with a config from the
attacker's tree. ``tool_env`` builds the environment from nothing: only the
names in the allowlist below reach a launch.

Always set: ``PATH``, a ``HOME`` that is one fresh temp directory per run (not
per launch), ``LC_ALL=C.UTF-8``, ``PYTHONSAFEPATH=1``, ``PYTHONUSERBASE`` (the
engine's own user base, so a tool installed with ``pip install --user`` stays
importable under the temp ``HOME``), and the per-tool extras the caller names.
On a run that is not a fork run, the proxy and certificate
variables (``_NETWORK_NAMES``) and the names in ``AI_ANALYZER_ENV_PASSTHROUGH``
also pass. A fork run gets neither. A proxy value that holds credentials is
dropped, with a warning that names the variable and never shows the value.

The passthrough list lives in module state, set once per run by
``configure_passthrough``. A contextvar does not work here: analyzers run in
``anyio.to_thread`` workers, which do not inherit the context.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import shutil
import site
import tempfile
import threading
from collections.abc import Iterable, Mapping

logger = logging.getLogger(__name__)

# Names that never pass, even when named in AI_ANALYZER_ENV_PASSTHROUGH.
_BLOCKED_NAMES = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "BEDROCK_API_KEY",
    }
)
_BLOCKED_PREFIXES = ("ACTIONS_", "AWS_")
# Any name that looks like a credential is refused, so a token this list does not know by
# name (GITLAB_TOKEN, CI_JOB_TOKEN, BITBUCKET_API_TOKEN, ...) cannot be passed by mistake.
_BLOCKED_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_PASSWD", "_APP_PASSWORD")
# Network settings that carry no engine secret. Tools behind a proxy or a private CA need them.
_NETWORK_NAMES = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
)  # fmt: skip
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_lock = threading.Lock()
_home: str | None = None
_passthrough: tuple[str, ...] = ()
_allow_passthrough = True
_fork_isolated = False
_warned_dropped: set[str] = set()  # network variables already reported, so one warning per run


def _carries_no_credentials(name: str, value: str) -> bool:
    """False for a proxy value that may hold a user name or password.

    A schemeless value such as ``user:pw@host:3128`` defeats URL parsing, so any ``@`` in a
    proxy variable counts as a credential and the value is dropped.
    """
    if name.upper() == "NO_PROXY" or not name.upper().endswith("_PROXY"):
        return True
    return "@" not in value


def is_blocked_name(name: str) -> bool:
    """True when *name* is a secret variable that must never reach a subprocess."""
    upper = name.upper()
    return (
        name in _BLOCKED_NAMES
        or upper.startswith(_BLOCKED_PREFIXES)
        or upper.endswith(_BLOCKED_SUFFIXES)
    )


def configure_passthrough(names: Iterable[str], *, allow_passthrough: bool = True) -> None:
    """Set the run-wide passthrough list. Call once, before any launch."""
    global _passthrough, _allow_passthrough
    with _lock:
        _passthrough = tuple(names)
        _allow_passthrough = allow_passthrough
        _warned_dropped.clear()


def configure_fork_isolation(active: bool) -> None:
    """Set the run-wide fork switch. Call once, before any launch.

    When active, an analyzer must not read its configuration from the pull request tree.
    """
    global _fork_isolated
    with _lock:
        _fork_isolated = active


def fork_isolated() -> bool:
    """True on a fork run, where an analyzer may use only a trusted or isolated config."""
    return _fork_isolated


def _cleanup_home() -> None:
    global _home
    with _lock:
        path, _home = _home, None
    if path:
        shutil.rmtree(path, ignore_errors=True)


def run_home() -> str:
    """The one temp HOME of this run. Created on first use, removed at exit."""
    global _home
    with _lock:
        if _home is None or not os.path.isdir(_home):
            _home = tempfile.mkdtemp(prefix="ai-pr-review-home-")
            atexit.register(_cleanup_home)
        return _home


def tool_env(
    extra: Mapping[str, str] | None = None,
    passthrough: Iterable[str] | None = None,
    allow_passthrough: bool | None = None,
) -> dict[str, str]:
    """Return the scrubbed environment for one launch.

    *extra* holds per-tool variables (for example ``TFLINT_PLUGIN_DIR``).
    *passthrough* and *allow_passthrough* default to the run-wide values from
    ``configure_passthrough``. A fork run sets the run-wide value to False. A name that is a secret is refused with a warning.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": run_home(),
        "LC_ALL": "C.UTF-8",
        "PYTHONSAFEPATH": "1",
    }
    # Python derives its user site from HOME. With the temp HOME, a tool installed by
    # `pip install --user` (semgrep in the direct action) would stop importing. The value
    # is a path and not a secret. It comes from the engine process, never from the repo.
    try:
        env["PYTHONUSERBASE"] = site.getuserbase()
    except (OSError, RuntimeError, KeyError) as exc:  # a missing user base must not stop the launch
        if "PYTHONUSERBASE" not in _warned_dropped:
            _warned_dropped.add("PYTHONUSERBASE")
            logger.warning(
                "analyzer environment: no PYTHONUSERBASE (%s), so a user-level pip install may not import",
                type(exc).__name__,
            )
    allow = _allow_passthrough if allow_passthrough is None else allow_passthrough
    names = _passthrough if passthrough is None else tuple(passthrough)
    if allow:
        for net in _NETWORK_NAMES:
            if net not in os.environ:
                continue
            if _carries_no_credentials(net, os.environ[net]):
                env[net] = os.environ[net]
            elif net not in _warned_dropped:
                _warned_dropped.add(net)
                logger.warning("analyzer environment: dropping %s, its value may hold credentials", net)
        for name in names:
            if not _NAME_RE.fullmatch(name):
                logger.warning("AI_ANALYZER_ENV_PASSTHROUGH: ignoring invalid name %r", name)
            elif is_blocked_name(name):
                logger.warning(
                    "AI_ANALYZER_ENV_PASSTHROUGH: refusing to pass secret variable %s", name
                )
            elif name in os.environ and not _carries_no_credentials(name, os.environ[name]):
                logger.warning(
                    "AI_ANALYZER_ENV_PASSTHROUGH: refusing %s, its value may hold credentials", name
                )
            elif name in os.environ:
                env[name] = os.environ[name]
    if extra:
        env.update(extra)
    return env


def git_env() -> dict[str, str]:
    """Scrubbed environment for a git launch. No prompt, no user config."""
    env = tool_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


# Put these first in every git argv: no repo hook runs, and the checkout owner may differ.
GIT_SAFE_ARGS = ("-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*")


def gh_env() -> dict[str, str]:
    """Environment for ``gh``: the basics plus the token (``gh`` needs it).

    ``gh`` gets its own empty HOME and config directory, apart from the HOME the analyzers
    share. An analyzer that runs repository-controlled code cannot then plant a ``gh`` or
    git config that the token-holding launch would read.
    """
    env = tool_env()
    home = tempfile.mkdtemp(prefix="ai-pr-review-gh-")
    atexit.register(shutil.rmtree, home, True)
    env["HOME"] = home
    env["GH_CONFIG_DIR"] = home
    env["XDG_CONFIG_HOME"] = home
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        env["GH_TOKEN"] = token
    # GitHub Enterprise Server settings, which only gh reads.
    for name in ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env
