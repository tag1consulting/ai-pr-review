# Contributing to AI PR Review

Quick recipes for the most common contribution types. For deep implementation details, see [docs/architecture-internals.md](docs/architecture-internals.md). For the compact AI-agent reference, see [CLAUDE.md](CLAUDE.md).

## Local setup

```bash
# Prerequisites: Python 3.11+, uv or pip
git clone git@github.com:tag1consulting/ai-pr-review.git
cd ai-pr-review
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"   # installs pytest, ruff, mypy, and runtime deps

# Run the test suite
python -m pytest tests/python/ -q

# Lint and type-check
ruff check ai_pr_review/
mypy ai_pr_review/
```

## Security canary tests

`tests/python/test_security_canary.py` (marked `@pytest.mark.security`) enforces the invariant that the action never executes any file from the checked-out workspace. See `SECURITY.md` for the full invariant statement.

The fixture in `tests/security/canary-workspace/` contains six tripwire files (`Makefile`, `setup.py`, `package.json`, `.pre-commit-config.yaml`, `conftest.py`, `.semgrep.yml`) designed to write sentinel files to `$CANARY_DIR` if the action ever executes them rather than reading them as data.

**A failure in a `@pytest.mark.security` test is a security regression, not a flaky test.** Do not skip it, xfail it, or delete it. Instead:

1. Identify which code path triggered the canary sentinel (the assertion message names the sentinels that fired).
2. Report the regression privately via [GitHub's private vulnerability reporting](https://github.com/tag1consulting/ai-pr-review/security/advisories/new) or email security@tag1consulting.com.
3. Do not merge the offending PR until the vulnerability is remediated.

## Adding a static analyzer

Static analyzers live in `ai_pr_review/analyzers/native/`.

### 1. Create the native Python analyzer

Create `ai_pr_review/analyzers/native/yourtool.py`. Follow the pattern of an existing simple analyzer (e.g. `hadolint.py` or `ruff.py`):

```python
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from ai_pr_review.findings.models import Finding
from ai_pr_review.manifest import ChangedFiles

logger = logging.getLogger(__name__)

_CONFIDENCE = 90
_SOURCE = "yourtool"


def _run_yourtool(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]:
    matching = [f for f in changed_files.source if Path(f).is_file() and f.endswith((".ext1", ".ext2"))]
    if not matching:
        return []

    if not shutil.which("yourtool"):
        logger.warning("[ai-pr-review] WARNING: yourtool not found; skipping.")
        return []

    result = subprocess.run(
        ["yourtool", "--json", *matching],
        capture_output=True, text=True, cwd=".", timeout=120,
    )
    findings: list[Finding] = []
    for item in _parse(result.stdout):
        findings.append(Finding(
            severity=_severity(item),
            confidence=_CONFIDENCE,
            file=item["file"],
            line=item.get("line"),
            finding=item["message"],
            source=_SOURCE,
            category="lint",
        ))
    return findings
```

Key rules (see any file in `ai_pr_review/analyzers/native/` for the full pattern, e.g. `ruff.py`):
- Signature is exactly `(changed_files: ChangedFiles, diff_file: Path) -> list[Finding]` (this is the `NativeAnalyzerFn` type alias in `bridge.py`). `ChangedFiles` (from `ai_pr_review/manifest.py`) is the pre-categorized, typed set of changed files; filter to the relevant typed list (`changed_files.python`, `changed_files.go`, `changed_files.source`, etc.) rather than re-deriving file types yourself.
- `Finding` comes from `ai_pr_review.findings.models`, not `ai_pr_review.models` (no such module exists).
- Return `[]` and log a `logger.warning("[ai-pr-review] WARNING: ...")` if the binary is missing (`shutil.which`), on a `subprocess.TimeoutExpired`, on an `OSError`, or on any other failure to run: every guard rail fails soft, never raises.
- Wrap each `Finding(...)` construction in its own `try/except (ValueError, TypeError)` so one malformed item doesn't drop the whole run.
- Hard-code the `source` field to your tool name as a module-level `_SOURCE` constant.
- Match the severity mapping used by existing analyzers: `"Critical"` → `"High"` → `"Medium"` → `"Low"`, with a module-level `_CONFIDENCE` constant (see the table in `docs/static-analyzers.md` for the range other analyzers use, roughly 80-95 by tool maturity).
- **`Finding.file` must be repo-relative**, matching the diff and the `changed_files` manifest it's built from (see `manifest.py`). Many CLI tools (ruff, eslint, phpcs, phpstan) resolve reported paths to absolute regardless of how the file was named on the command line. If your tool does this, strip the prefix with `ai_pr_review.analyzers.native._paths.strip_workspace_prefix()` before constructing the `Finding`. It prefers `GITHUB_WORKSPACE` when set, falling back to `os.getcwd()`, so it works whether cwd is the checkout root (local/dev) or not (the container case). Do not hand-roll a `str(Path.cwd()) + "/"` strip: that leaks an absolute path whenever cwd != `GITHUB_WORKSPACE`, silently downgrading every such finding's diff-scope match to out-of-diff/Low (see issue #713, and its recurrence at #846). `findings/scope.py`'s `apply_diff_scope` logs a warning when this happens, so check the run log for `"absolute file path"` if a new analyzer's findings look suspiciously all-Low.

### 2. Register in the bridge

In `ai_pr_review/analyzers/bridge.py`, import your function and add an `AnalyzerSpec` entry to the `_ANALYZERS` list:

```python
from ai_pr_review.analyzers.native.yourtool import _run_yourtool
# ...
_ANALYZERS: list[AnalyzerSpec] = [
    # ... existing entries ...
    AnalyzerSpec("yourtool", ["source"], _run_yourtool),
]
```

`AnalyzerSpec`'s second field is `required_file_types`: a list of `ChangedFiles` attribute names (e.g. `["python"]`, `["go"]`) that gates eligibility: the analyzer only runs when at least one of those lists is non-empty. Pass `[]` to always run (like `semgrep`/`trufflehog`/`docs-drift-check`). `ANALYZER_NAMES` (used by the `analyzers`/`exclude-analyzers` allowlist validation) derives automatically from this list: no separate registration needed there.

**Also add your analyzer's name to `_ANALYZER_PREFIXES` in `ai_pr_review/findings/scope.py`.** This is a second, easy-to-miss registration site: without it, your analyzer's findings are never diff-scoped, never rolled up, and never counted as corroborating an LLM agent's finding on the same issue.

### 3. Add Python tests

Create `tests/python/test_analyzer_yourtool.py` with fixture-based tests. See `tests/python/test_analyzer_ruff.py` for the pattern: a `_make_cf()` helper building a `ChangedFiles` instance, module-qualified `patch("ai_pr_review.analyzers.native.yourtool.shutil.which", ...)` and `.subprocess.run` mocks (never invoke the real binary in unit tests), guard-rail tests (binary absent, timeout, bad exit code, malformed output) grouped separately from finding-content tests, and bridge-integration tests at the tail confirming `run_analyzers` dispatches to your `native_fn` and skips it when no eligible files are present.

### 4. Update documentation

- Add a row to the analyzer table in `docs/static-analyzers.md` and the analyzer-count/module map in `CLAUDE.md`
- Add your analyzer's name to both valid-name lists in `action.yml` (`analyzers` and `exclude-analyzers` input descriptions)
- If bundled in the container, add the install step to `Dockerfile`

## Adding an agent

### 1. Create the prompt

Create `prompts/<agent-name>.md`. The prompt must instruct the model to output a `json-findings` fenced code block. Look at existing prompts for the pattern.

### 2. Register in the agent roster

Add an `AgentSpec` entry to `ai_pr_review/agents/roster.py` with the agent name, prompt path, tier (1 or 2: controls parallel dispatch group), `max_output_tokens`, `full_mode_only` flag, `conditional_trigger` (file-pattern or `None`), and `context_enrichment_eligible` flag. `max_output_tokens` is this agent's default output-token budget. Anyone can raise or lower it per-run without editing code via `AI_MAX_TOKENS_<AGENT_NAME_UPPER_SNAKE>` (issue #191), so pick a value that reflects the agent's typical output size rather than a defensive maximum. If the agent composes its own `LLMRequest` outside the tier-dispatch path (as `pr-summarizer`/`issue-linker` do), resolve its default from `get_agent("<name>").max_output_tokens` rather than hardcoding a literal. Issue #847 was exactly this drift (a hand-typed `4096` silently diverged from the roster's own `16384`).

### 3. Add conditional gate logic (if needed)

If the agent should only run when specific files change, set `conditional_trigger` to a glob/regex pattern; the gate evaluation lives in `ai_pr_review/agents/gates.py`.

### 4. Add unit tests

Add unit-test coverage in `tests/python/agents/` for any custom gate logic.

### 5. Wire up governance

Set `has_findings_trailer=True` on the agent's `AgentSpec` entry (#802; formerly membership in a `_AGENTS_WITH_FINDINGS_TRAILER` frozenset in `ai_pr_review/agents/dispatch.py`). This is what actually makes `dispatch.effective_prompt()` inject `prompts/_governance.md` (the Three Laws and the five governance rules), `prompts/_knowledge-cutoff.md`, and `prompts/_trailer-findings.md` into the agent's prompt. An agent left at the default `has_findings_trailer=False` runs with no governance, no version-hallucination guard, and no findings-schema instruction, and will silently emit unparseable output.

### 6. Enable suggestions (optional)

If your agent produces concrete line-level fixes, set `suggestion_eligible=True` on its `AgentSpec` entry (only meaningful alongside `has_findings_trailer=True`) so `dispatch.effective_prompt()` appends `prompts/suggestion-addendum.md` when suggestions are enabled.

## Adding a language profile

1. Create `language-profiles/<language>.md`: the filename (without `.md`) must match the lowercase language key returned by `detect_language()` in `ai_pr_review/languages.py`.
2. Register the new extension(s) in `ai_pr_review/languages.py:_EXT_MAP` if they are not already mapped.
3. The file content is injected verbatim into the agent prompt context when that language is detected in the diff.
4. See [CLAUDE.md](CLAUDE.md#adding-a-language-profile) for the full extension-to-language mapping.

## Adding a VCS provider

This is a larger contribution. The pattern:

1. Create `ai_pr_review/vcs/<provider>.py` following the structure of `ai_pr_review/vcs/bitbucket.py` or `ai_pr_review/vcs/gitlab.py`.
2. Implement the `VcsProvider` protocol defined in `ai_pr_review/vcs/protocol.py`: `get_last_reviewed_sha`, `get_summary_body`, `get_pr_description`, `post_summary`, `post_findings`, `resolve_stale`, `advance_sha_watermark`, and `post_skip_comment`.
3. Register the new provider in `ai_pr_review/vcs/__init__.py` and wire it into `ai_pr_review/cli.py`.
4. Add tests in `tests/python/vcs/test_<provider>.py`.
5. Add a setup guide in `docs/<provider>-setup.md`.

See [docs/architecture-internals.md](docs/architecture-internals.md#multi-provider-support-github--bitbucket-cloud--gitlab) for how the provider abstraction works.

## End-to-end test harness

`tests/e2e/` is a deterministic Python harness that validates the built review container against real throwaway PRs/MRs on the GitHub, GitLab, and Bitbucket test repos, verifying posted output with plain code (telemetry JSON + fetched comments/annotations) rather than LLM-transcribed shell output.

**What it's for:** release-gate validation (see CLAUDE.md's Release process) and local reproduction of a suspected posting/formatting/model regression against a real platform.

**Required env vars:** `E2E_GITHUB_TOKEN` (+ optional `E2E_GITHUB_REVIEWER_TOKEN`), `E2E_GITLAB_TOKEN`, `E2E_BITBUCKET_EMAIL`/`E2E_BITBUCKET_TOKEN`, `E2E_ANTHROPIC_API_KEY` (falls back to `ANTHROPIC_API_KEY`). See `tests/e2e/README.md` for the full table.

**Exit codes:** `0` pass, `1` product failure (the review ran but produced incorrect behavior), `2` infra failure (auth, quota, rate limit, cost-ceiling skip, timeout, or a cleanup failure on the pass path).

**CHECKPOINT:** `run` and `preflight` make real, billed LLM API calls and real platform API calls against the shared test repos. Never invoke either (locally via `tests/e2e/run-local.sh` or via CI's `workflow_dispatch`) without first stopping and getting explicit human confirmation for that specific invocation. `plan` is the only free, fully offline subcommand.

Unit tests for the harness's pure verification logic (`tests/e2e/verify.py`) live in `tests/python/e2e_harness/` and run as part of the normal `python -m pytest tests/python` suite (module invocation, so `tests.e2e.*` imports resolve): no network calls, no cost.

## Which branch to target

Feature and other planned-change PRs target the current release branch (`release/vX.Y.Z`). Ask a maintainer for the branch name if none is open. Bugfix PRs, meaning a defect fix with no new feature, setting, or behavior option, target `main` directly, and the maintainer cuts a patch release from `main`. Dependency PRs from Renovate also target `main`. If you are not sure which one applies, ask a maintainer. See the "Branching model" and "Bugfix path" sections in `CLAUDE.md` for why and for how a release is cut.

## Pre-PR checklist

Before opening a pull request:

- [ ] `python -m pytest tests/python/ -q`: all tests pass
- [ ] `ruff check ai_pr_review/` and `mypy ai_pr_review/`: no new lint or type errors
- [ ] Update `CLAUDE.md` if you changed interfaces (new env vars, changed function signatures)
- [ ] If you added an `AI_*` env var, register it in `_KNOWN_AI_VARS` in `ai_pr_review/config.py` and add a `from_env()` field. Otherwise the engine raises `ConfigError` at startup
- [ ] If you added an input to `container-action/action.yml` (or `action.yml`), also forward it to `container-action` from `.github/workflows/slash-commands.yml`'s review-dispatch step, unless it's genuinely GitHub-context/connection plumbing rather than a review-tuning knob. Issues #516 and #863 both shipped an input that worked on the automatic `pull_request`-triggered review but silently had no effect on `/ai-pr-review rescan`/`review-full` because this step was skipped. `tests/python/test_slash_commands_container_action_parity.py` enforces this for every input not explicitly exempted there: add a new input to its exemption list (with a reason) only if it's genuinely not a review-tuning knob. That step pins `container-action` to a release commit (`@<sha> # vX.Y.Z`, as the repo requires SHA-pinned actions), so a new input only reaches `rescan`/`review-full` after the pin moves to a release that has it. Bump the pin after the release tag (see "Release process" in CLAUDE.md), and keep the `# vX.Y.Z` comment so Renovate can do it
- [ ] Update `README.md` and `docs/` pages if you changed user-facing behavior
- [ ] `CHANGELOG.md` entries describe merged code in this PR only: never planned or intended follow-up work tracked on a separate issue. If a PR's own description promises a future pass, do not write that pass's outcome into the changelog until it actually merges
- [ ] Run `/comprehensive-review --quick` to catch issues before the CI review

## Code style

- Python code follows PEP 8; ruff enforces E, F, W, I, UP, B, and SIM rule sets
- Native analyzer modules use the mock env var pattern for testing: never call real binaries in tests. One deliberate exception is `TestRealCheckov` in `tests/python/test_analyzer_checkov.py`: it runs the real checkov, pinned to the Dockerfile version in CI, because the trusted-config security property (#1102) cannot be checked with a mock. It skips when checkov is absent, and `CHECKOV_REQUIRED_IN_TESTS=1` turns that skip into a failure
- Findings JSON uses the schema documented in [docs/architecture-internals.md](docs/architecture-internals.md#agent-output-schema)
