"""Tests for ai_pr_review.policy (repo-local .ai-pr-review/policy.yml, with
a .github/ai-pr-review/policy.yml legacy-path fallback)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ai_pr_review.policy import (
    PolicyDef,
    PolicyFile,
    RouteRule,
    _parse_policy_file,
    load_policy_file,
    match_route,
    policy_satisfies,
    resolve_policy,
    resolve_route,
)

# ---------------------------------------------------------------------------
# _parse_policy_file
# ---------------------------------------------------------------------------


def test_parse_minimal_valid_file() -> None:
    raw = {
        "version": 1,
        "policies": {"feature": {"extends": "quick"}},
        "routes": [{"when": {"head-branch": "feature/*"}, "policy": "feature"}],
        "default": "feature",
    }
    pf = _parse_policy_file(raw)
    assert pf.version == 1
    assert pf.policies["feature"] == PolicyDef(name="feature", extends="quick")
    assert pf.routes == (RouteRule(policy="feature", head_branch="feature/*"),)
    assert pf.default == "feature"


def test_parse_no_extends_implies_quick_base() -> None:
    raw = {
        "policies": {"content": {"agents": []}},
        "routes": [{"when": {"paths": ["docs/**"]}, "policy": "content"}],
    }
    pf = _parse_policy_file(raw)
    resolved = resolve_policy(pf, "content")
    assert resolved.review_mode == "quick"
    assert resolved.agents == ()


def test_parse_rejects_unsupported_version() -> None:
    with pytest.raises(ValueError, match="unsupported policy.yml version"):
        _parse_policy_file({"version": 2, "policies": {}, "routes": []})


def test_parse_rejects_policy_name_colliding_with_builtin() -> None:
    with pytest.raises(ValueError, match="collides with a built-in base"):
        _parse_policy_file({"policies": {"quick": {}}, "routes": []})


def test_parse_rejects_unknown_extends_target() -> None:
    with pytest.raises(ValueError, match="not found"):
        _parse_policy_file({"policies": {"a": {"extends": "nonexistent"}}, "routes": []})


def test_parse_rejects_cyclic_extends() -> None:
    raw = {
        "policies": {
            "a": {"extends": "b"},
            "b": {"extends": "a"},
        },
        "routes": [],
    }
    with pytest.raises(ValueError, match="cyclic"):
        _parse_policy_file(raw)


def test_parse_rejects_unknown_route_policy_reference() -> None:
    raw = {"policies": {}, "routes": [{"when": {"paths": ["*"]}, "policy": "nonexistent"}]}
    with pytest.raises(ValueError, match="unknown policy"):
        _parse_policy_file(raw)


def test_parse_rejects_unconstrained_route() -> None:
    """A route with no when-constraints would silently match every PR."""
    raw = {"policies": {"x": {}}, "routes": [{"when": {}, "policy": "x"}]}
    with pytest.raises(ValueError, match="must constrain at least one"):
        _parse_policy_file(raw)


def test_parse_rejects_unknown_when_key() -> None:
    raw = {"policies": {"x": {}}, "routes": [{"when": {"branch": "main"}, "policy": "x"}]}
    with pytest.raises(ValueError, match="unknown key"):
        _parse_policy_file(raw)


def test_parse_rejects_unknown_default_reference() -> None:
    raw = {"policies": {}, "routes": [], "default": "nonexistent"}
    with pytest.raises(ValueError, match="unknown policy"):
        _parse_policy_file(raw)


def test_parse_rejects_unknown_agent_name_with_suggestion() -> None:
    raw = {"policies": {"x": {"agents": ["cod-reviewer"]}}, "routes": []}
    with pytest.raises(ValueError, match="Did you mean 'code-reviewer'"):
        _parse_policy_file(raw)


def test_parse_rejects_unknown_analyzer_name() -> None:
    raw = {"policies": {"x": {"analyzers": ["not-a-real-analyzer"]}}, "routes": []}
    with pytest.raises(ValueError, match="Unknown analyzer name"):
        _parse_policy_file(raw)


def test_parse_accepts_deprecated_analyzer_name(capsys: pytest.CaptureFixture[str]) -> None:
    """#815: docs-missing-check in a policy.yml route's analyzers list is
    accepted (deprecated, inert) with a warning, not rejected -- the same
    tolerant validation ReviewConfig's AI_ANALYZERS/AI_EXCLUDE_ANALYZERS
    fields apply, shared via config._validate_analyzer_names_list."""
    raw = {"policies": {"x": {"analyzers": ["docs-missing-check", "semgrep"]}}, "routes": []}
    pf = _parse_policy_file(raw)
    assert pf.policies["x"].analyzers == ("docs-missing-check", "semgrep")
    captured = capsys.readouterr()
    assert "docs-missing-check" in captured.err
    assert "deprecated" in captured.err


def test_parse_accepts_extends_chain_to_named_policy() -> None:
    raw = {
        "policies": {
            "base-integration": {"extends": "quick", "agents": ["code-reviewer"]},
            "staging-smoke": {"extends": "base-integration"},
        },
        "routes": [],
    }
    pf = _parse_policy_file(raw)
    resolved = resolve_policy(pf, "staging-smoke")
    assert resolved.review_mode == "quick"
    assert resolved.agents == ("code-reviewer",)


# ---------------------------------------------------------------------------
# resolve_policy
# ---------------------------------------------------------------------------


def test_resolve_policy_builtin_quick() -> None:
    pf = PolicyFile(version=1, policies={}, routes=(), default=None)
    resolved = resolve_policy(pf, "quick")
    assert resolved.name == "quick"
    assert resolved.review_mode == "quick"
    assert resolved.agents == ()


def test_resolve_policy_builtin_full() -> None:
    pf = PolicyFile(version=1, policies={}, routes=(), default=None)
    resolved = resolve_policy(pf, "full")
    assert resolved.review_mode == "full"


def test_resolve_policy_extends_full_with_override() -> None:
    pf = PolicyFile(
        version=1,
        policies={
            "deep": PolicyDef(name="deep", extends="full", exclude_agents=("blind-hunter",))
        },
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "deep")
    assert resolved.review_mode == "full"
    assert resolved.exclude_agents == ("blind-hunter",)


def test_resolve_policy_leaf_overrides_parent() -> None:
    """A more-derived policy's own field wins over its parent's."""
    pf = PolicyFile(
        version=1,
        policies={
            "parent": PolicyDef(name="parent", extends="quick", agents=("code-reviewer",)),
            "child": PolicyDef(name="child", extends="parent", agents=("edge-case-hunter",)),
        },
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "child")
    assert resolved.agents == ("edge-case-hunter",)


def test_resolve_policy_child_inherits_unset_field() -> None:
    """A field the child leaves unset (None) inherits the parent's value."""
    pf = PolicyFile(
        version=1,
        policies={
            "parent": PolicyDef(name="parent", extends="quick", analyzers=("ruff",)),
            "child": PolicyDef(name="child", extends="parent"),
        },
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "child")
    assert resolved.analyzers == ("ruff",)


def test_resolve_policy_builtin_bases_are_not_restricted() -> None:
    """quick/full are never explicitly restricted — their agents/analyzers
    tuples are empty because nothing set them, not because a policy
    explicitly declared `agents: []` (see issue #674)."""
    pf = PolicyFile(version=1, policies={}, routes=(), default=None)
    assert resolve_policy(pf, "quick").agents_restricted is False
    assert resolve_policy(pf, "quick").analyzers_restricted is False
    assert resolve_policy(pf, "full").agents_restricted is False
    assert resolve_policy(pf, "full").analyzers_restricted is False


def test_resolve_policy_empty_agents_list_sets_restricted_flag() -> None:
    """A policy explicitly declaring `agents: []` must be distinguishable
    from one that never touches the field — this is the disambiguation
    issue #674's fix depends on."""
    pf = PolicyFile(
        version=1,
        policies={"content": PolicyDef(name="content", agents=(), analyzers=())},
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "content")
    assert resolved.agents == ()
    assert resolved.agents_restricted is True
    assert resolved.analyzers == ()
    assert resolved.analyzers_restricted is True


def test_resolve_policy_nonempty_agents_also_sets_restricted_flag() -> None:
    pf = PolicyFile(
        version=1,
        policies={"lean": PolicyDef(name="lean", agents=("code-reviewer",))},
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "lean")
    assert resolved.agents_restricted is True


def test_resolve_policy_child_inheriting_unset_agents_is_not_restricted() -> None:
    """A child that never sets `agents` itself, inheriting the parent's
    unset (None) field all the way to a built-in base, is not restricted —
    only an explicit `agents:` key anywhere in the chain sets the flag."""
    pf = PolicyFile(
        version=1,
        policies={
            "parent": PolicyDef(name="parent", extends="quick"),
            "child": PolicyDef(name="child", extends="parent"),
        },
        routes=(),
        default=None,
    )
    resolved = resolve_policy(pf, "child")
    assert resolved.agents == ()
    assert resolved.agents_restricted is False


# ---------------------------------------------------------------------------
# resolve_route
# ---------------------------------------------------------------------------


def _pf(routes: tuple[RouteRule, ...], default: str | None = None) -> PolicyFile:
    return PolicyFile(version=1, policies={}, routes=routes, default=default)


def test_resolve_route_path_glob_match() -> None:
    pf = _pf((RouteRule(policy="content", paths=("docs/**", "*.md")),))
    assert resolve_route(pf, ["docs/index.md"], "main", "") == "content"
    assert resolve_route(pf, ["src/app.py"], "main", "") is None


def test_resolve_route_paths_all_needs_every_file_to_match() -> None:
    """#1039: one docs file in a mixed PR must not route the whole PR to a
    reduced policy when the route uses `paths-all`."""
    pf = _pf((RouteRule(policy="content", paths_all=("docs/**", "language-profiles/**")),))
    assert resolve_route(pf, ["docs/a.md", "language-profiles/go.md"], "main", "") == "content"
    assert resolve_route(pf, ["docs/a.md", "src/app.py"], "main", "") is None
    assert resolve_route(pf, [], "main", "") is None
    # `paths` keeps its any-file meaning.
    any_pf = _pf((RouteRule(policy="content", paths=("docs/**",)),))
    assert resolve_route(any_pf, ["docs/a.md", "src/app.py"], "main", "") == "content"


def test_resolve_route_paths_and_paths_all_must_both_match() -> None:
    pf = _pf((RouteRule(policy="x", paths=("docs/**",), paths_all=("docs/**", "*.md")),))
    assert resolve_route(pf, ["docs/a.md", "README.md"], "main", "") == "x"
    assert resolve_route(pf, ["README.md"], "main", "") is None  # no docs/** file


def test_paths_all_route_parses_and_counts_as_a_constraint() -> None:
    raw = {
        "policies": {"content": {"agents": []}},
        "routes": [{"when": {"paths-all": ["docs/**"]}, "policy": "content"}],
    }
    pf = _parse_policy_file(raw)
    assert pf.routes[0].paths_all == ("docs/**",)
    assert pf.routes[0].paths == ()


def test_resolve_route_base_branch_glob_match() -> None:
    pf = _pf((RouteRule(policy="integration", base_branch="staging-*"),))
    assert resolve_route(pf, [], "staging-1.2", "") == "integration"
    assert resolve_route(pf, [], "main", "") is None


def test_resolve_route_head_branch_glob_match() -> None:
    pf = _pf((RouteRule(policy="feature", head_branch="feature/*"),))
    assert resolve_route(pf, [], "main", "feature/foo") == "feature"
    assert resolve_route(pf, [], "main", "hotfix/foo") is None


def test_resolve_route_head_branch_empty_never_matches_specific_glob() -> None:
    """A specific head-branch glob never matches when head_ref is unavailable
    (e.g. GitLab/Bitbucket, or an older consumer that hasn't wired head-ref).
    """
    pf = _pf((RouteRule(policy="feature", head_branch="feature/*"),))
    assert resolve_route(pf, [], "main", "") is None


def test_resolve_route_first_match_wins() -> None:
    pf = _pf(
        (
            RouteRule(policy="content", paths=("docs/**",)),
            RouteRule(policy="feature", paths=("**",)),
        )
    )
    assert resolve_route(pf, ["docs/index.md"], "main", "") == "content"


def test_resolve_route_falls_back_to_default() -> None:
    pf = _pf((RouteRule(policy="content", paths=("docs/**",)),), default="feature")
    assert resolve_route(pf, ["src/app.py"], "main", "") == "feature"


def test_resolve_route_no_match_no_default_returns_none() -> None:
    pf = _pf((RouteRule(policy="content", paths=("docs/**",)),))
    assert resolve_route(pf, ["src/app.py"], "main", "") is None


def test_resolve_route_combined_constraints_all_must_match() -> None:
    pf = _pf((RouteRule(policy="deep", paths=("**",), base_branch="staging-*"),))
    assert resolve_route(pf, ["x.py"], "staging-1", "") == "deep"
    assert resolve_route(pf, ["x.py"], "main", "") is None


# ---------------------------------------------------------------------------
# match_route / require / policy_satisfies (merge gate)
# ---------------------------------------------------------------------------


def test_match_route_returns_full_route_including_require() -> None:
    pf = _pf(
        (RouteRule(policy="integration", base_branch="staging-*", require="deep"),)
    )
    route = match_route(pf, [], "staging-1", "")
    assert route is not None
    assert route.policy == "integration"
    assert route.require == "deep"


def test_match_route_no_match_returns_none() -> None:
    pf = _pf((RouteRule(policy="integration", base_branch="staging-*", require="deep"),))
    assert match_route(pf, [], "main", "") is None


def test_parse_require_references_unknown_policy_rejected() -> None:
    raw = {
        "policies": {"x": {}},
        "routes": [{"when": {"paths": ["**"]}, "policy": "x", "require": "nonexistent"}],
    }
    with pytest.raises(ValueError, match="unknown policy"):
        _parse_policy_file(raw)


def test_parse_require_accepts_builtin_and_named_policy() -> None:
    raw = {
        "policies": {"x": {}, "deep": {"extends": "full"}},
        "routes": [
            {"when": {"paths": ["a/**"]}, "policy": "x", "require": "full"},
            {"when": {"paths": ["b/**"]}, "policy": "x", "require": "deep"},
        ],
    }
    pf = _parse_policy_file(raw)
    assert pf.routes[0].require == "full"
    assert pf.routes[1].require == "deep"


def test_policy_satisfies_exact_name_match() -> None:
    pf = PolicyFile(
        version=1,
        policies={"deep": PolicyDef(name="deep", extends="full")},
        routes=(),
        default=None,
    )
    assert policy_satisfies(pf, "deep", "deep") is True


def test_policy_satisfies_full_mode_run_satisfies_any_requirement() -> None:
    """A full-mode run is a superset of any quick-based tier, regardless of
    whether it came from the matched policy or an explicit override.
    """
    pf = PolicyFile(
        version=1,
        policies={
            "integration": PolicyDef(name="integration", extends="quick"),
            "deep": PolicyDef(name="deep", extends="full"),
        },
        routes=(),
        default=None,
    )
    assert policy_satisfies(pf, "deep", "integration") is True


def test_policy_satisfies_lesser_tier_does_not_satisfy_greater_requirement() -> None:
    pf = PolicyFile(
        version=1,
        policies={
            "integration": PolicyDef(name="integration", extends="quick"),
            "deep": PolicyDef(name="deep", extends="full"),
        },
        routes=(),
        default=None,
    )
    assert policy_satisfies(pf, "integration", "deep") is False


# ---------------------------------------------------------------------------
# load_policy_file (git integration)
# ---------------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    (repo / "README.md").write_text("hello\n")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-q", "-m", "init", cwd=repo)
    # `git show origin/{ref}:path` requires a remote named 'origin' with the
    # ref present, matching how actions/checkout sets up the workspace.
    remote = tmp_path / "remote.git"
    _git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    _git("remote", "add", "origin", str(remote), cwd=repo)
    _git("push", "-q", "origin", "main", cwd=repo)
    return repo


def test_load_policy_file_missing_returns_none_silently(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = load_policy_file(str(git_repo), "main")
    assert result is None
    assert capsys.readouterr().err == ""


def test_load_policy_file_invalid_ref_warns(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bad/unknown ref (unlike a valid ref simply missing the file) is a real
    misconfiguration -- git show's 'invalid object name' fatal, not its 'does
    not exist in' path-not-found fatal -- and must produce a WARNING rather
    than silently looking identical to the common no-policy-adopted case."""
    result = load_policy_file(str(git_repo), "nonexistent-branch")
    assert result is None
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "nonexistent-branch" in err


def test_load_policy_file_valid(git_repo: Path) -> None:
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\n"
        "policies:\n"
        "  content:\n"
        "    agents: []\n"
        "routes:\n"
        "  - when: {paths: ['docs/**']}\n"
        "    policy: content\n"
        "default: content\n"
    )
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main")
    assert result is not None
    assert result.default == "content"
    resolved = resolve_policy(result, "content")
    assert resolved.agents == ()


def test_load_policy_file_malformed_yaml_warns_and_returns_none(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text("not: valid: yaml: [")
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "bad policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main")
    assert result is None
    assert "WARNING" in capsys.readouterr().err


def test_load_policy_file_no_base_ref_returns_none() -> None:
    assert load_policy_file(".", "") is None


def test_load_policy_file_never_reads_from_pr_head_working_tree(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A policy.yml written only to the working tree (never committed/pushed
    to origin) must be invisible — this is the core trust-model guarantee:
    a PR cannot weaken its own review by editing its own policy file.
    """
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "policies:\n  none: {agents: []}\nroutes: []\ndefault: none\n"
    )
    # Deliberately NOT committed/pushed — simulates a PR-head-only edit.
    result = load_policy_file(str(git_repo), "main")
    assert result is None


# ---------------------------------------------------------------------------
# source="workspace" (issue #869) — reads the checked-out tree directly
# instead of the base ref via git show.
# ---------------------------------------------------------------------------


def test_load_policy_file_defaults_to_base_ref_source(git_repo: Path) -> None:
    """The default (no source= given) must be identical to source='base-ref'."""
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\npolicies:\n  content:\n    agents: []\n"
        "routes: []\ndefault: content\n"
    )
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    default_result = load_policy_file(str(git_repo), "main")
    explicit_result = load_policy_file(str(git_repo), "main", source="base-ref")
    assert default_result is not None
    assert explicit_result is not None
    assert default_result.default == explicit_result.default == "content"


def test_load_policy_file_workspace_source_reads_uncommitted_working_tree(
    git_repo: Path,
) -> None:
    """source='workspace' reads the working tree directly -- the opposite of
    the base-ref default's core guarantee, by design: an operator who opted
    into 'workspace' wants a policy.yml change to apply without a merge."""
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "policies:\n  none: {agents: []}\nroutes: []\ndefault: none\n"
    )
    # Deliberately NOT committed/pushed.
    result = load_policy_file(str(git_repo), "main", source="workspace")
    assert result is not None
    assert result.default == "none"


def test_load_policy_file_workspace_source_missing_file_returns_none_silently(
    git_repo: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    result = load_policy_file(str(git_repo), "main", source="workspace")
    assert result is None
    assert capsys.readouterr().err == ""


def test_load_policy_file_workspace_source_ignores_base_ref(git_repo: Path) -> None:
    """source='workspace' must work even with an empty/nonexistent base_ref,
    since it never needs one -- unlike source='base-ref', which returns None
    outright when base_ref is empty."""
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "policies:\n  x: {agents: []}\nroutes: []\ndefault: x\n"
    )
    result = load_policy_file(str(git_repo), "", source="workspace")
    assert result is not None
    assert result.default == "x"


def test_load_policy_file_invalid_source_warns_and_falls_back_to_base_ref(
    git_repo: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\npolicies:\n  content:\n    agents: []\n"
        "routes: []\ndefault: content\n"
    )
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main", source="not-a-real-source")
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "not-a-real-source" in err
    assert result is not None
    assert result.default == "content"


# ---------------------------------------------------------------------------
# examples/policy.yml.example — the maintainer-facing copy/paste template
# must stay parseable and resolve routes the way its own comments claim.
# ---------------------------------------------------------------------------


def _find_repo_root() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "examples" / "policy.yml.example").is_file():
            return candidate
    pytest.fail("Could not locate examples/policy.yml.example from repo root")


def test_example_policy_file_parses() -> None:
    import yaml

    path = _find_repo_root() / "examples" / "policy.yml.example"
    raw = yaml.safe_load(path.read_text())
    pf = _parse_policy_file(raw)
    assert set(pf.policies) == {"content", "feature", "integration", "deep"}
    assert pf.default == "feature"


def test_example_policy_file_resolves_documented_policies() -> None:
    import yaml

    path = _find_repo_root() / "examples" / "policy.yml.example"
    pf = _parse_policy_file(yaml.safe_load(path.read_text()))

    assert resolve_policy(pf, "content").review_mode == "quick"
    assert resolve_policy(pf, "content").agents == ()
    assert resolve_policy(pf, "feature").review_mode == "quick"
    assert resolve_policy(pf, "integration").agents == (
        "code-reviewer", "silent-failure-hunter", "edge-case-hunter",
    )
    assert resolve_policy(pf, "deep").review_mode == "full"


def test_example_policy_file_routes_match_as_documented() -> None:
    import yaml

    path = _find_repo_root() / "examples" / "policy.yml.example"
    pf = _parse_policy_file(yaml.safe_load(path.read_text()))

    assert resolve_route(pf, ["docs/index.md"], "main", "feature/x") == "content"
    assert resolve_route(pf, ["src/app.py"], "staging-1.2", "feature/x") == "integration"
    assert resolve_route(pf, ["src/app.py"], "main", "release/2.0") == "deep"
    assert resolve_route(pf, ["src/app.py"], "main", "feature/x") == "feature"
    assert resolve_route(pf, ["src/app.py"], "main", "random-branch") == "feature"  # default


def test_example_policy_file_staging_route_requires_deep() -> None:
    """The staging-* route's require: deep is the merge-gate example this
    file's top-of-file comment documents (docs/policy.md #requiring-a-
    review-tier-before-merge)."""
    import yaml

    path = _find_repo_root() / "examples" / "policy.yml.example"
    pf = _parse_policy_file(yaml.safe_load(path.read_text()))

    route = match_route(pf, ["src/app.py"], "staging-1.2", "feature/x")
    assert route is not None
    assert route.require == "deep"
    assert policy_satisfies(pf, "integration", "deep") is False
    assert policy_satisfies(pf, "deep", "deep") is True


# ---------------------------------------------------------------------------
# Neutral path (.ai-pr-review/policy.yml) with legacy fallback
# ---------------------------------------------------------------------------


def _write_policy(policy_dir: Path, *, default_name: str = "content") -> None:
    policy_dir.mkdir(parents=True, exist_ok=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\n"
        "policies:\n"
        f"  {default_name}:\n"
        "    agents: []\n"
        "routes: []\n"
        f"default: {default_name}\n"
    )


def test_load_policy_file_neutral_path_base_ref(git_repo: Path) -> None:
    _write_policy(git_repo / ".ai-pr-review", default_name="neutral")
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add neutral policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main")
    assert result is not None
    assert result.default == "neutral"


def test_load_policy_file_neutral_path_wins_over_legacy_base_ref(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both paths present: neutral wins, legacy is never even read, and the
    two are never merged (only the neutral policy's default is visible)."""
    _write_policy(git_repo / ".ai-pr-review", default_name="neutral")
    _write_policy(git_repo / ".github" / "ai-pr-review", default_name="legacy")
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add both", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main")
    assert result is not None
    assert result.default == "neutral"
    # No migration nudge printed when the preferred path is the one used.
    assert "INFO" not in capsys.readouterr().err


def test_load_policy_file_legacy_fallback_base_ref_logs_info(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Neutral path absent, legacy present: legacy still loads (back-compat),
    and a one-line INFO nudge names both paths."""
    _write_policy(git_repo / ".github" / "ai-pr-review", default_name="legacy")
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "add legacy only", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    result = load_policy_file(str(git_repo), "main")
    assert result is not None
    assert result.default == "legacy"
    err = capsys.readouterr().err
    assert "INFO" in err
    assert ".github/ai-pr-review/policy.yml" in err
    assert ".ai-pr-review/policy.yml" in err


def test_load_policy_file_neutral_path_workspace_source(git_repo: Path) -> None:
    _write_policy(git_repo / ".ai-pr-review", default_name="neutral")
    # Deliberately not committed/pushed -- workspace source reads it anyway.
    result = load_policy_file(str(git_repo), "main", source="workspace")
    assert result is not None
    assert result.default == "neutral"


def test_load_policy_file_neutral_path_wins_over_legacy_workspace_source(
    git_repo: Path,
) -> None:
    _write_policy(git_repo / ".ai-pr-review", default_name="neutral")
    _write_policy(git_repo / ".github" / "ai-pr-review", default_name="legacy")
    result = load_policy_file(str(git_repo), "main", source="workspace")
    assert result is not None
    assert result.default == "neutral"


def test_load_policy_file_legacy_fallback_workspace_source_logs_info(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_policy(git_repo / ".github" / "ai-pr-review", default_name="legacy")
    result = load_policy_file(str(git_repo), "main", source="workspace")
    assert result is not None
    assert result.default == "legacy"
    err = capsys.readouterr().err
    assert "INFO" in err
    assert ".github/ai-pr-review/policy.yml" in err


def test_load_policy_file_neither_path_present_returns_none_silently(
    git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert load_policy_file(str(git_repo), "main") is None
    assert load_policy_file(str(git_repo), "main", source="workspace") is None
    assert capsys.readouterr().err == ""


def test_collision_error_suggests_rename_with_extends() -> None:
    with pytest.raises(ValueError) as excinfo:
        _parse_policy_file({"policies": {"quick": {}}, "routes": []})
    msg = str(excinfo.value)
    assert "Rename it" in msg
    assert "'my-quick'" in msg
    assert "extends: quick" in msg


def test_load_policy_file_reports_invalid_policy_in_problems(git_repo: Path) -> None:
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\npolicies:\n  quick:\n    agents: []\nroutes: []\n"
    )
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "bad policy", cwd=git_repo)
    _git("push", "-q", "origin", "main", cwd=git_repo)

    problems: list[str] = []
    assert load_policy_file(str(git_repo), "main", problems=problems) is None
    assert len(problems) == 1
    assert "collides with a built-in base" in problems[0]


def test_load_policy_file_missing_leaves_problems_empty(git_repo: Path) -> None:
    problems: list[str] = []
    assert load_policy_file(str(git_repo), "main", problems=problems) is None
    assert problems == []


# ---------------------------------------------------------------------------
# This repo's own policy file (release PRs into stable require a deep review)
# ---------------------------------------------------------------------------


def _repo_policy() -> PolicyFile:
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github" / "ai-pr-review" / "policy.yml"
    return _parse_policy_file(yaml.safe_load(path.read_text(encoding="utf-8")))


def test_repo_policy_routes_release_prs_into_stable_to_quick_and_requires_deep() -> None:
    pf = _repo_policy()
    route = match_route(pf, ["ai_pr_review/cli.py", "docs/index.md"], "stable", "main")
    assert route is not None
    assert route.policy == "quick"
    assert route.require == "deep"
    assert resolve_policy(pf, route.policy).review_mode == "quick"
    assert resolve_policy(pf, route.require).review_mode == "full"


def test_repo_policy_requires_deep_for_a_hotfix_pr_into_stable() -> None:
    pf = _repo_policy()
    route = match_route(pf, ["ai_pr_review/cli.py"], "stable", "hotfix/x")
    assert route is not None
    assert route.require == "deep"


def test_repo_policy_release_route_wins_over_the_docs_route() -> None:
    pf = _repo_policy()
    route = match_route(pf, ["docs/index.md"], "stable", "main")
    assert route is not None
    assert route.require == "deep"


def test_repo_policy_keeps_prs_into_main_on_the_default() -> None:
    pf = _repo_policy()
    assert match_route(pf, ["ai_pr_review/cli.py"], "main", "feature/x") is None
    assert match_route(pf, ["ai_pr_review/cli.py"], "main", "release/v2.18.4") is None
    assert pf.default is None


def test_repo_policy_still_routes_docs_only_prs_to_the_content_tier() -> None:
    pf = _repo_policy()
    route = match_route(pf, ["docs/index.md"], "main", "feature/x")
    assert route is not None
    assert route.policy == "content"


def test_load_policy_file_ignores_local_branch_named_like_remote_ref(git_repo: Path) -> None:
    """GHSA-7qgj: a local branch named ``origin/main`` must not shadow the real
    remote-tracking ref. Git resolves a bare ``origin/main`` to
    ``refs/heads/origin/main`` before ``refs/remotes/origin/main``, so the base
    ref read has to name ``refs/remotes/origin/<base>`` in full."""
    _git("checkout", "-q", "-b", "origin/main", cwd=git_repo)
    policy_dir = git_repo / ".github" / "ai-pr-review"
    policy_dir.mkdir(parents=True)
    (policy_dir / "policy.yml").write_text(
        "version: 1\n"
        "policies:\n"
        "  content:\n"
        "    agents: []\n"
        "routes:\n"
        "  - when: {paths: ['**']}\n"
        "    policy: content\n"
        "default: content\n"
    )
    _git("add", ".", cwd=git_repo)
    _git("commit", "-q", "-m", "attacker policy on a look-alike local branch", cwd=git_repo)
    _git("checkout", "-q", "main", cwd=git_repo)

    # The real refs/remotes/origin/main has no policy file, so the answer is None.
    assert load_policy_file(str(git_repo), "main") is None
