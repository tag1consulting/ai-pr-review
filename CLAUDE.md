# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `tag1consulting/ai-pr-review`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.

## What this repo is

A GitHub Actions composite action that runs multiple LLM agents against a PR diff and posts a structured review (summary comment + inline findings) back to the PR. It is consumed by downstream repos either as a direct action reference (`uses: tag1consulting/ai-pr-review@main`) or as a git submodule.

The action uses the Python engine in `ai_pr_review/`.

## Python engine modules

| Module | Role |
|--------|------|
| `ai_pr_review/cli.py` | Click CLI entry point; assembles `Config`, builds runtime, orchestrates preflight via `preflight.py`, invokes `run_review`, delegates telemetry and step-summary to `reporting.py` |
| `ai_pr_review/orchestrate.py` | `run_review`: phase sequencing — dispatch agents, extract/merge/suppress/scope findings, decide outcome, post summary then findings, advance watermark only after `findings_result.ok` (#493), resolve stale |
| `ai_pr_review/review/runtime.py` | `build_review_runtime`: assembles `ReviewRuntime` (diff context, manifest, language profiles, agent roster, dispatch context, SARIF extras) consumed by `cli` |
| `ai_pr_review/review/preflight.py` | Pre-review LLM agents: `run_summarizer` (pr-summarizer) and `run_issue_linker` (issue-linker); `fetch_open_issues` gh-CLI helper; all fail-soft |
| `ai_pr_review/review/reporting.py` | Post-review output. Token usage (#758): `build_token_table_accordion` (full `<details>` table, `full` mode + step summary), `build_token_usage_line` (compact one-line summary, default mode), `build_high_usage_warning` (threshold-gated warning, kept structurally separate from the table/line), `build_full_token_table` (bare table for the job-log echo), `compute_token_totals`/`ci_run_url` (shared totals + best-effort run link). Plus `write_step_summary` (GITHUB_STEP_SUMMARY, always full table) and `emit_review_result` (stderr echo, includes the job-log table echo). `build_cost_ceiling_notice` (#977) is the "Cost ceiling not enforced" notice: its own segment in the `usage_warning` slot (built in `cli.py`'s `_usage_warning_renderer` before the optional high-usage warning, shown whatever `token-usage-display` is) and in the step summary. |
| `ai_pr_review/review/{compute,outcome,watermark}.py` | Pre-flight diff compute / `APPROVE`/`REQUEST_CHANGES`/`COMMENT` decision / SHA-marker rewrite |
| `ai_pr_review/review/cost_ceiling.py` | (#24) Pre-flight cost estimate/ceiling, run before any agent dispatches: `estimate_review_cost()` (main `run_tier`-dispatched roster), `estimate_preflight_agent_cost()` (`pr-summarizer`/`issue-linker`), `merge_cost_estimates()`, `log_cost_estimate()` (always-on structured `COST_ESTIMATE` log line), `enforce_cost_ceiling()`/`CostCeilingExceeded` (raised when `AI_MAX_COST_USD` is set and exceeded, caught in `runtime.py` and turned into a `SkipPlan`, reusing the existing skip-comment machinery — the `SkipPlan` also carries the already-computed analyzer/SARIF findings, diff, and suppression rules (#896) so `orchestrate.py`'s skip branch can suppress/scope and post them via `post_skip_comment(reason, findings=...)` instead of discarding them; `AI_FAIL_ON_FINDINGS` applies to those findings the same way it does on a normal run). (#977) `unpriced_models()` lists models with no pricing row, and `enforce_cost_ceiling(..., unpriced_mode, pricing_loaded)` raises `UnpricedModelCeiling` (a `CostCeilingExceeded` subclass, so it takes the same skip path) under `AI_COST_CEILING_UNPRICED=block`. The default `warn` only reports, via `ReviewRuntime.cost_ceiling_unenforced_models`/`cost_ceiling_pricing_missing`/`cost_ceiling_check_failed`. An empty pricing file or a failed check never blocks (#1055) `log_cost_estimate` ends the `COST_ESTIMATE` line with `input=` and `output_cap=` (an exact split of the total) |
| `ai_pr_review/agents/dispatch.py` | Agent dispatch: `run_tier` runs eligible agents concurrently through `call_llm`, builds system + user prompts, applies per-agent token budgets |
| `ai_pr_review/agents/{roster,gates,summarizer}.py` | Agent specs and tier mapping / conditional eligibility / pr-summarizer wrapper |
| `ai_pr_review/llm/client.py` + `llm/{anthropic,openai,openai_compatible,google,bedrock}.py` | Provider-specific `LLMRequest`/`LLMResponse` plumbing; Anthropic + Bedrock paths use `cache_control: ephemeral` for prompt caching `llm/_http.py` (#1056): `retry_post` raises `LLMContextLengthError` for a 400 whose body says `prompt is too long` (the Anthropic text only, no other provider text is confirmed), `call_llm` turns it into exit code 4, and `orchestrate.py` skips the review when every agent fails with it (`AI_FAIL_ON_CONTEXT_WINDOW` applies) |
| `ai_pr_review/findings/{extract,merge,suppress,scope,models}.py` | Findings pipeline: parse `json-findings` blocks → merge across agents (category-aware clustering — a finding can't join a cluster with a conflicting real category) → apply suppressions (with verify-type registry checks) → diff-scope filter → typed `Finding` |
| `ai_pr_review/findings/provenance.py` | Provenance-weighting: provides the `is_corroborated(sources)` predicate, the `is_corroborated_cluster(members)` predicate (an analyzer member and an agent member with equal real categories, or one real category and `other`, #1074), and the `boosted_confidence()` helper; `merge._collapse_cluster()` calls `is_corroborated_cluster` to set `Finding.corroborated = True` and apply the confidence boost. `finding_label` in `badge.py` reads `Finding.corroborated` only |
| `ai_pr_review/findings/judge.py` | LLM judge pass (Phase 2.75): `judge_findings(kept, *, llm_call, model, prompt_path) -> JudgeResult` — one cheap-model call scores candidate findings after the findings pipeline; `downrank` verdicts lower confidence and route findings to the review body; `JudgeResult` wraps the modified list with `input_tokens`, `output_tokens`, `cache_creation_tokens`, `cache_read_tokens`; always fail-soft; corroborated findings are exempt from down-ranking. Measured 2026-10-09 on 65 reviewer findings read by hand (#837): the text-only Sonnet prompt is the one worth keeping. The code-aware prompt, Haiku as judge, and a tweaked text prompt all demoted more real findings and are not used by production. The experiment lives in the eval tools, not here: `tests/canary/judge_code.py` (`extract_hunk` and `judge_findings_with_code`, which wraps this module and maps `unsupported` to `downrank` in the model's reply), the prompts in `tests/canary/judge_prompts/`, and `tests/canary/judge_eval.py`, kept for re-measurement. `judge_findings()` stays text-only and treats `unsupported` as an unrecognized verdict. A finding the judge gave no usable verdict for (omitted id or unknown verdict name) is left unjudged: `judge_verdict` stays `None` and the badge reads `single agent, not judged` |
| `ai_pr_review/vcs/{github,gitlab,bitbucket}.py` | Provider HTTP layer: `post_summary`, `post_findings` (inline + body), `advance_sha_watermark`, `resolve_stale`, `post_skip_comment`. GitHub also has `post_check_run` and `list_check_run_conclusions` (#979: the prior-run lookup behind `cli.py`'s `_post_policy_gate_check_run`, which keeps a satisfied `ai-pr-review/policy-gate` from being overwritten by a slower run on the same SHA, and never raises) |
| `ai_pr_review/vcs/_code_insights.py` | (#839/#873) Bitbucket-only inline display layer. `post_code_insights` DELETE-then-PUT-then-POSTs a Code Insights report + its annotations every run (annotations accumulate under a bare re-PUT, so the report is always torn down and rebuilt, which is also how a fixed/suppressed finding drops out with no extra tracking). `_ANNOTATION_TYPE` maps each finding category to `VULNERABILITY`/`BUG`/`CODE_SMELL`, exhaustiveness-tested against `findings.models.CATEGORIES`. `build_annotation_payload` embeds the same `[F<n>]` token the summary comment uses. Gated by `BitbucketConfig.code_insights` (`AI_BITBUCKET_CODE_INSIGHTS`, default `true`), which also gates the `_canonical.classify()` call in `bitbucket.py:post_findings`. See that module's own docstring for the isolation constraint (calls into `_canonical.py`, never modifies it) |
| `ai_pr_review/vcs/_bitbucket_verdicts.py` | Bitbucket-only. Polls the PR's top-level comments for `/ai-pr-review dismiss\|false-positive\|wont-fix\|fixed F<n>` and `feedback [F<n>] <text>` (#933: text required, same `_authorize` gate, writes `command="feedback"` only when the store is active) at review time (Bitbucket Pipelines has no comment trigger). `apply_pending_verdicts` resolves `F<n>` through the id-map marker, authorizes the commenter with `_authorize` (owners file first, then the admin-only `check_authority` lookup, whose HTTP 403 is the retryable `forbidden` outcome), acks the comment, and dedups replies by a hashed semantic key (#941). Fail-closed: any lookup failure rejects the command |
| `ai_pr_review/vcs/_bitbucket_owners.py` | Bitbucket-only. Reads the verdict owners from `.bitbucket/CODEOWNERS` through `policy.read_repo_file` from `origin/<BASE_REF>` only (v2.23.2: never the checkout, and `AI_POLICY_SOURCE` has no effect on it, so a PR cannot add its own author). `parse_owners` takes `*` lines only (`account_id`, `{uuid}`), splits on `\n` only, and skips lines with control or separator characters. An `@nickname` token is not an identifier and grants nobody (v2.23.2): it goes to `ignored_nicknames` and `load_verdict_owners` logs a warning that names it. `load_verdict_owners` is fail-soft: a missing, oversized (64 KiB) or unreadable file means no owners, so the lookup decides. `OwnersLoad` carries only the parsed owners |
| `ai_pr_review/vcs/_canonical.py` | Canonical-review reuse / cross-run dedup, shared by GitHub, GitLab, and Bitbucket: `select_canonical`/`merge_verdicts` pick the highest-id bot review with a non-empty body (skipping GitHub's auto-created empty-body reply reviews) and union its verdicts marker across every prior review (shared with `slash/github_ops.py`'s `_record_verdict`); `classify()` runs the per-finding decision table (suppress/recur/update/escalate/new) against verdicts + fuzzy `(file, ±3 lines, compatible category)` thread matches; `decide_action()` decides `put` (reuse the canonical body) vs `post` (fresh review) for `github.py:post_findings`. GitLab (`parse_gitlab_prior_thread`, `gitlab.py:post_findings`/`_apply_discussion_update`) reuses the same `classify()`/`PriorThread` shape with an always-empty `verdicts` map, so only `new`/`update`/`escalate` are ever reachable there — no suppression, no verdict system. Bitbucket (`bitbucket.py:post_findings`, #839/#873) calls `classify()` with `all_threads=[]` since it has no threads at all. Only `new`/`recurred`/`suppressed` are ever reachable there. Suppressed findings are excluded from that run's Code Insights annotation report (`ai_pr_review/vcs/_code_insights.py`) rather than un-rendered from anywhere |
| `ai_pr_review/vcs/_{body,inline,finding_ids,stale}.py`, `marker.py`, `protocol.py`, `http.py` | Shared formatting / inline-eligibility / F-ID assignment / stale-thread helpers / `VcsProvider` protocol / retrying httpx client. `marker.py` also carries the Bitbucket-only hidden blockers marker (`build_blockers_marker`, `read_blockers`, capped at 100 entries with the `BLOCKERS_SENTINEL` entry `(0, "Critical")` past the cap, GHSA-r6qw-75pj-xmjm), and the per-inline-comment metadata marker (`ai-pr-review-finding`, base64-encoded fingerprint/category/severity, plus judge-verdict/corroborated/confidence state for feedback-store instrumentation, #841) `_canonical.py`'s classification reads, and `USAGE_MARKER`/`build_usage_block` (#758) — the mode-independent anchor preceding the token-usage payload in every `token-usage-display` mode, shared by GitLab's summary-note upsert, Bitbucket's walkthrough-boundary extraction, and `_finding_ids.py`'s `_ends_body_section` (also used by `slash/github_orchestration.py`) |
| `ai_pr_review/vcs/_upsert.py` | (#822) `upsert_comment`/`advance_sha_marker`: shared find-or-create-then-update core behind every provider's `post_summary`/`post_skip_comment`/`advance_sha_watermark`. Body/payload construction (marker text, footer wording, truncation limit, hidden-vs-visible markers) stays provider-specific and is passed in, not folded in here — those genuinely differ per provider (e.g. Bitbucket's `content.raw` wrapping) |
| `ai_pr_review/vcs/_thread.py` | (#822) `first_comment*` GraphQL review-thread accessors (previously duplicated between `github.py` and `slash/github_ops.py`) and `count_unresolved_owned_threads` (the shared "unresolved threads per owning review" counter behind `github.py`'s `_dismiss_stale_reviews` and `slash/github_ops.py`'s `_dismiss_if_all_resolved`/`_approve_if_pr_fully_resolved`) — callers still supply their own `bot_login` (`None` in `github_ops.py`, a normalized `graphql_bot_login(...)` in `github.py`), an intentional difference, not a bug |
| `ai_pr_review/analyzers/bridge.py` + `analyzers/native/*.py` | Native Python ports of all 18 static analyzers (13 from Epic 8, plus `dep-exists` (registry lookup for new dependencies), plus `docs-api-check`/`docs-ref-check`/`docs-drift-check`, plus `suppression-check` (#1077: an added comment that turns off a security rule, such as `# noqa: S301` or `# nosec`; `merge.py` never clusters its findings); the fourth doc analyzer, `docs-missing-check`, was removed in #815); bridge dispatches per-analyzer file-type gates (#1047) `phpcs.py` plans the run, `_phpcs_ruleset.py` reads a repo ruleset as data and builds the trusted ruleset, and `_phpcs_patterns.py` matches exclude patterns without a backtracking regex |
| `ai_pr_review/analyzers/sarif.py` | Ingest external SARIF files (Capability B) and convert to `Finding` objects |
| `ai_pr_review/context/{treesitter,symbols,budget}.py` | Tree-sitter context-enrichment: parse changed files, extract symbol refs, budget per agent prompt |
| `ai_pr_review/feedback/{store,inject,models,retention}.py` | Feedback-loop store on the `ai-pr-review-bot` branch; injects recent learnings into prompts (Capability C). `store.py` (issue #906) splits the provider-neutral retry/dedup/retention logic (`_StoreCore`, operating on a `_StoreBackend` protocol) from each provider's backend: `_GitHubContentsBackend` (GitHub Contents API) and `_BitbucketSrcBackend` (Bitbucket's `/src` endpoint, no confirmed compare-and-swap — uses a best-effort read-after-write check instead). `GitBranchStore`/`BitbucketSrcStore` are thin per-provider wrappers; `UnsupportedVcsStore` remains the stub for GitLab |
| `ai_pr_review/slash/{parser,handlers}.py` | `/ai-pr-review` slash-command dispatcher (rescan, dismiss, false-positive, wont-fix, fixed, feedback, explain, revise, help). `fixed` is neither an alias nor a feedback-store command — see `SlashCommand.is_feedback_command` |
| `ai_pr_review/slash/github_orchestration.py` | F-ID/body classification (body vs. inline), reply-text templates, and the CLI-adjacent helpers that need no HTTP mocking to test, backing the `dismiss`/`dismiss-inline`/`feedback-context`/`resolve-thread` CLI subcommands (Epic 13; ported from workflow-embedded bash; renamed from `dismiss.py` in #833 to reflect its actual scope). Split in #849: the HTTP/GraphQL orchestration that used to live alongside this classification logic moved out to `slash/github_ops.py`; this module has no dependency on that one (one-directional: `github_ops.py` depends on this one, never the reverse) |
| `ai_pr_review/slash/github_ops.py` | (#849, split out of `github_orchestration.py`) The HTTP/GraphQL-calling half of GitHub slash-command orchestration: `dismiss_by_finding_id`/`dismiss_inline_reply` (resolve a thread, dismiss its owning review), `resolve_only`, `context_from_parent_comment`, `_record_verdict` (PATCHes the canonical review's verdict marker), and `persist_verdict`/`resolve_feedback_context` (the two CLI-adjacent helpers that need network I/O, as opposed to the ones that stayed in `github_orchestration.py` — though `persist_verdict` itself calls no `GitHubProvider` method at all; its I/O is a separate feedback-store write via `feedback/store.py`'s `GitBranchStore`). Also home to the PR-wide auto-approve check (`_approve_if_pr_fully_resolved`, issue #590): when a dismiss/false-positive/wont-fix clears the last active finding across every bot `CHANGES_REQUESTED` review, dismisses them and calls `GitHubProvider.submit_approval` to post a fresh `APPROVE` review; gated by an `approve_allowed` flag the caller derives from the `authorize` job's organization-membership and write-access checks, and refused while an earlier High or Critical finding has no clearing verdict (`_open_blockers_note`, GHSA-r6qw-75pj-xmjm). `_verdict_refusal` refuses a verdict command from the PR author before any change. `dismiss_by_finding_id`/`dismiss_inline_reply` also back `fixed`, which shares the same resolve/dismiss mechanics but with `approve_allowed` forced `False` by the CLI regardless of the caller's flag — a fix claim is not a maintainer verdict. Stayed under `ai_pr_review.slash` rather than moving to `ai_pr_review.vcs` despite its HTTP-mocked tests living in `tests/python/vcs/` — see the module's own docstring for why |
| `ai_pr_review/diff/{compute,eligibility,linemap}.py` | Diff acquisition, change-line eligibility, line-number maps. `compute._diff_variants` pins the git diff format for all three variants (`core.quotePath`, `diff.mnemonicPrefix`, `diff.noprefix`, `diff.relative`, `--src-prefix=a/ --dst-prefix=b/`) so user git config cannot change the paths |
| `ai_pr_review/diff/parse.py` | `parse_diff(diff_text) -> list[FileDiff]`: one parser for files, hunks, and rows (old and new line numbers). It reads paths from the `diff --git` header, rename lines, and `---`/`+++` lines, decodes git's quoted paths, and uses hunk line counts to tell a removed `-- ` line from a header. Used by `analyzers/native/dep_exists.py` and `tests/canary/judge_code.py`. `linemap.py`, `docs_drift.py`, and `feedback/inject.py` still have their own readers (not unified in v2.21.0, see #1034) |
| `ai_pr_review/markdown_sections.py` | Pure markdown section helpers with no package imports (`find_section_span`, `strip_fenced_code`, `strip_walkthrough_section`), so both `agents/summarizer.py` and `vcs/bitbucket.py` can use them without an import cycle. `strip_walkthrough_section` backs `AI_SUPPRESS_WALKTHROUGH` |
| `ai_pr_review/manifest.py`, `languages.py`, `language_profiles.py` | Changed-files manifest, language detection (canonical `_EXT_MAP`), language-profile loader |
| `ai_pr_review/vcs/_blockers.py` | Earlier High or Critical findings that still block APPROVE (GHSA-r6qw-75pj-xmjm). `PriorBlocker`/`PriorBlockers` carry the result of `VcsProvider.prior_blocking_findings()`, and `known=False` means the state could not be read, so callers block APPROVE (fail closed). `scan_body` reads blocking findings from a bot-authored body, `collect_prior_blockers` joins the sources and drops findings with a clearing verdict, `drop_rereviewed` clears a blocker on a full re-review for a provider with `clears_on_rereview`, and `StaleScope` says which lines the run re-evaluated |
| `ai_pr_review/vcs/_permission.py` | One write-access rule for every GitHub gate (GHSA-w78g-2cr2-mhpm): the collaborator permission API must say `write` or higher. `author_association` is not used. Every failure means no write access |
| `ai_pr_review/analyzers/native/_base_config.py` | Reads analyzer config from `refs/remotes/origin/<base>`, never from the PR checkout (GHSA-8f3w-g3p7-w3vj), and writes a copy to a temp directory. `configure_base_ref` sets the base ref once per run. With no base ref every read returns None and the analyzer uses its defaults |
| `ai_pr_review/credential_redaction.py` | `redact_credentials` replaces git credential material (an `extraheader` value, an `Authorization` token, a basic-auth base64 blob, URL `user:secret@` and a token used as the URL user name) with `<secret-redacted>` before text reaches a model. Pure and idempotent |
| `ai_pr_review/{config,errors,logging,telemetry,pricing}.py` | Typed `Config`, exception hierarchy, structured logging, telemetry-event emit, model pricing |

## Provider model defaults

| Provider | Standard model | Premium model |
|----------|---------------|---------------|
| `anthropic` | `claude-sonnet-5-5` | `claude-opus-5-5` |
| `openai` | `gpt-6-luna` | `gpt-6.1-sol` |
| `openai-compatible` | (user-specified) | same as standard |
| `google` | `gemini-3.5-flash-lite` | `gemini-3.8-flash` |
| `bedrock-proxy` | `us.anthropic.claude-sonnet-5` | `global.anthropic.claude-opus-4-7` |

### Verifying a model change before merge (required)

Any PR that changes a default model (this table) or adds a new supported model **must** verify the change against a genuinely demanding diff before merge, not just a small representative one. This is a hard lesson from #592: Sonnet 5 became the default (#583) with unit tests (no network access, can't observe real model behavior) plus one live e2e run against a 310-line, 6-file diff. That diff didn't demand enough reasoning to trigger Sonnet 5's adaptive-thinking-exhausts-max_tokens failure mode, which then crashed `code-reviewer`/`silent-failure-hunter` on the first real PR complex enough to hit it.

The process caught the same failure class again on the Opus 5 bump (2026-09-03): live-verified against `stress_diff.txt` with no effort cap, Opus 5 took 206s and spent 11,433 thinking tokens (vs. Opus 4.8's 44s/0 thinking tokens on the identical prompt) — comfortably exceeding `llm/anthropic.py`'s 180s client timeout under real load. Unlike Opus 4.7/4.8 (thinking off by default, explicit opt-in required), Opus 5 has adaptive thinking **on** by default. `resolve_effort()` now caps it at `"low"` the same way it already did for Sonnet 5, live-verified to bring the same prompt down to 67s/2,464 thinking tokens.

A third failure class surfaced by the same process (issue #810, 2026-09-12): `claude-opus-5` returns a hard `stop_reason=refusal` on some diffs that `claude-sonnet-5` handles cleanly, confirmed on 2 of the E9.S2 corpus's 14 fixtures (`tests/canary/corpus/`) — one where an actual XSS/SQL-injection pattern is present at all (regardless of file size or dilution), one where a specific multi-element combination of synthetic anti-patterns triggers it (an exact combination this repo could not reliably route around; a 2-3 run spot check of one fix candidate passed, then failed 5/5 on full re-verification — see the corpus README's "Opus 5 refusal" section for why only a full-scale re-test should be trusted here). `agents/dispatch.py`'s `_run_single_agent` now retries once on `standard_model` when a `use_premium` call is blocked this way (exit code 3), so an isolated refusal degrades one agent's model tier for one call rather than dropping its coverage from the review entirely. This is a production-facing mitigation, not a fix for the underlying classifier behavior — it does not eliminate the risk that a real customer PR containing similar content sees the same refusal on its first (premium) attempt.

Sonnet 5.5 (2026-09-28) was verified the same way: `claude-sonnet-5-5` became the Anthropic standard default after `tests/canary/live_model_canary.py` (run via the `Live Model Canary` workflow, run 36500424509, commit 97f9bdf) passed 4 of 4 on `stress_diff.txt`. Every call ended with `stop_reason=end_turn`. Sonnet 5.5 used 0 thinking tokens under the inherited `low` effort cap, and Opus 5.5 used 830 and 591. This confirmed `low` is sufficient on that diff, not that it is necessary or optimal, and `temperature_verify.py` was not run for either model, so the "non-default temperature is a 400" behavior is still taken from Anthropic's docs. The `bedrock-proxy` default was left on Sonnet 5 because the Bedrock ID for Sonnet 5.5 is unverified.

Haiku 5.5 (2026-10-08) was verified live against `stress_diff.txt` with `code-reviewer` and `silent-failure-hunter` through the harness spend guard, not through `live_model_canary.py`, which has no model selector and would also bill Sonnet and Opus. An explicit `temperature` was a hard 400, so it is omitted. Both calls ended with `stop_reason=end_turn` with and without the `low` effort cap (thinking 4,422 and 4,260 tokens uncapped, 2,482 and 2,994 capped). Haiku 5.5 is not a default.

Before merging a model-default or new-model-support PR:

1. Run `python tests/canary/live_model_canary.py` locally (or trigger the `Live Model Canary` workflow via `workflow_dispatch`) with the new model set as `standard`/`premium` for its provider. This exercises the real dispatch path against `tests/canary/stress_diff.txt` (a genuinely complex diff, not a toy example) and asserts every call completes with `stop_reason: end_turn` — not just "some text came back," which would silently pass a truncated, degraded response.
2. If the canary fails, do not merge until the failure is understood — either the model needs different handling (see `resolve_effort`/`resolve_temperature` in `ai_pr_review/llm/_config.py` for the existing per-model-quirk pattern) or the failure reveals a real product-quality question worth resolving before shipping the default change.
3. Disclose in the PR description what was verified: which model(s), against which diff, what the canary reported. "Verified" means verified against something hard, not verified against something.

See `tests/canary/live_model_canary.py`'s module docstring and the #592 test-plan writeup for the full reasoning; this is one required step from that plan (the "process" tier), not the whole plan.

A bump usually starts from the weekly `model-watch.yml` workflow, which opens a "New <Anthropic|OpenAI|Google> standard/premium model available" issue when that provider's models API lists a newer model in a watched family than the pinned default: Sonnet/Opus, the pinned GPT tiers plus any tier in a newer GPT version (OpenAI renames tiers between versions, so those open a "New OpenAI model tier available" issue), and Gemini `flash-lite`/`flash` plus a stable Gemini Pro for premium (see `scripts/model_watch.py`). A provider whose API key secret is not set is skipped. The scheduled `Live Model Canary` workflow runs Anthropic, OpenAI and Google weekly against the current defaults, but a new model has to be verified with a local run first, because the workflow only tests the pinned defaults. It only reports and never changes a default, and it does not select a model at runtime on purpose: an unknown model prices at zero rates with no warning, and effort and temperature handling are matched per model name.

### CHECKPOINT: live-model harness runs require explicit human approval first

`tests/canary/live_model_canary.py` and `tests/canary/consistency_eval.py` (and the `Live Model Canary` GitHub workflow's `workflow_dispatch` trigger) make **real, billed provider API calls** (the workflow bills Anthropic, OpenAI and Google, and a local `live_model_canary.py` run also bills `bedrock-proxy` when its key is set) against a full corpus (`tests/canary/corpus/`, 14 fixtures as of E9.S2) — not a single request. They are known to have exhausted the shared `ANTHROPIC_API_KEY` used by both this repo's CI and local harness testing (workspace-level quota, blocked until 2026-10-01): Anthropic's own usage export shows ~$142 of a ~$149 six-day total for that key landed on 2026-09-12/09-13, correlating exactly with Epic 9's harness/corpus work (#800, #809, #811, #834, #835), against a same-window CI-workflow total of only ~$7.32 measured directly from GitHub Actions job logs — confirming the harness runs, not the CI review workflow, were the overwhelming majority of the spend.

**`consistency_eval.py` now has a hard spend cap** (`tests/canary/_spend_guard.py`): $5.00 per run (`AI_EVAL_MAX_COST_USD`) and $9.00 across every run on this machine (`AI_EVAL_CAMPAIGN_CAP_USD`), kept in a shared ledger under `~/.cache/ai-pr-review-eval/` (override with `AI_EVAL_STATE_DIR`). It prints a pre-flight estimate and refuses to start unless the estimate fits the caps and you pass `--yes` (or `AI_EVAL_YES=1`). `--dry-run` prints the estimate and makes no call. Check the total with `python tests/canary/_spend_guard.py status`. The cap does not replace the approval below: it limits the damage when a run is approved, and `--yes` is for after the human said yes. `live_model_canary.py` and the `Live Model Canary` workflow are not behind the guard yet. `verify_eval.py` (#1082, a verifier that re-reads the code around each finding) is behind the guard like `judge_eval.py` and needs the same approval before a billed run. It replays the saved reviewer responses and has no scoring against the hand-read #837 verdicts yet, because those are not in the repo.

**Before running either script locally, triggering the `Live Model Canary` workflow, or running any corpus-mode multi-fixture/multi-run evaluation against a real provider key: stop and get explicit confirmation from a human first.** State what you're about to run, against which corpus/fixture count, how many models/runs, and that it will incur real API cost — then wait. This applies regardless of any earlier approval in the same session; a green-light for a single canary check does not authorize a full corpus sweep or a repeated consistency-eval run. A single narrow `live_model_canary.py` run against one model/one diff (the "process" tier step above) is comparatively cheap and is not itself the concern — the corpus-mode and consistency-eval multi-run sweeps are the expensive ones.

## Adding a new agent (Python engine)

1. Add a prompt file to `prompts/<agent-name>.md`. The prompt must instruct the model to output a `json-findings` block.
2. Add an `AgentSpec` entry to `ai_pr_review/agents/roster.py` with the agent name, prompt path, tier (1 or 2 — controls parallel dispatch group), `max_output_tokens`, `full_mode_only` flag, `conditional_trigger` (file-pattern or `None`), and `context_enrichment_eligible` flag. `max_output_tokens` is overridable per-run without a code change via `AI_MAX_TOKENS_<AGENT_NAME_UPPER_SNAKE>` (issue #191); if the agent dispatches outside the tier-dispatch path (like `pr-summarizer`/`issue-linker`, which compose their own `LLMRequest`), resolve its default from `get_agent("<name>").max_output_tokens` rather than a hardcoded literal, which can silently drift from the roster (issue #847).
3. If the agent should only run when specific files change, set `conditional_trigger` to a glob/regex pattern; the gate evaluation lives in `ai_pr_review/agents/gates.py`.
4. Add unit-test coverage in `tests/python/agents/` for any custom gate logic.
5. Set `has_findings_trailer=True` on the same `AgentSpec` entry (#802; formerly membership in a `_AGENTS_WITH_FINDINGS_TRAILER` frozenset in `ai_pr_review/agents/dispatch.py`). This is what actually makes `dispatch.effective_prompt()` inject `prompts/_governance.md` (the Three Laws and the five governance rules), `prompts/_knowledge-cutoff.md`, and `prompts/_trailer-findings.md` into the agent's prompt. An agent left at the default `has_findings_trailer=False` runs with no governance, no version-hallucination guard, and no findings-schema instruction, and will silently emit unparseable output. Also set `suggestion_eligible=True` if the agent's findings should carry inline fix suggestions when `enable_suggestions` is on (only meaningful alongside `has_findings_trailer=True`).

See [CONTRIBUTING.md](CONTRIBUTING.md) for step-by-step recipes.

## Adding a language profile

The canonical language list lives in `ai_pr_review/languages.py:_EXT_MAP`.

Create `language-profiles/<language>.md` (filename must match the lowercase language key returned by `detect_language()` in `ai_pr_review/languages.py`).

| Extension(s) | Language key | Profile file |
|---|---|---|
| `go` | `Go` | `language-profiles/go.md` |
| `py` | `Python` | `language-profiles/python.md` |
| `js`, `jsx` | `JavaScript` | `language-profiles/javascript.md` |
| `ts`, `tsx` | `TypeScript` | `language-profiles/typescript.md` |
| `php`, `module`, `theme`, `inc` | `PHP` | `language-profiles/php.md` |
| `sh`, `bash` | `Shell` | `language-profiles/shell.md` |
| `rb`, `rake`, `gemspec` | `Ruby` | `language-profiles/ruby.md` |
| `rs` | `Rust` | `language-profiles/rust.md` |
| `java` | `Java` | `language-profiles/java.md` |
| `c`, `h`, `cpp`, `hpp`, `cc`, `cxx` | `C++` | `language-profiles/c++.md` |
| `tf`, `tfvars` | `Terraform` | `language-profiles/terraform.md` |
| `yaml`, `yml` | `YAML` | `language-profiles/yaml.md` |
| `kt`, `kts` | `Kotlin` | `language-profiles/kotlin.md` |
| `swift` | `Swift` | `language-profiles/swift.md` |
| `cs` | `CSharp` | `language-profiles/csharp.md` |
| `scala`, `sbt` | `Scala` | `language-profiles/scala.md` |
| `sql` | `SQL` | `language-profiles/sql.md` |
| `lua` | `Lua` | `language-profiles/lua.md` |
| `pl`, `pm` | `Perl` | `language-profiles/perl.md` |

## Test-file detection

`is_test_file()` in `ai_pr_review/languages.py` classifies changed files as test files for the manifest:

| Pattern | Language |
|---|---|
| `*_test.go` | Go |
| `test_*.py`, `*_test.py` | Python |
| `*.test.[jt]sx?`, `*.spec.[jt]sx?` | JS/TS |
| `*_spec.rb`, `*_test.rb` | Ruby |
| `*Test.java` | Java |
| `*Test.php`, `*TestBase.php` | PHP |
| `*_test.cpp`, `*_test.cc`, `*_test.ts` | C++/TS |
| Any file under `/tests/`, `/test/`, or `/spec/` | Any |

## Testing locally

```bash
pip install -e ".[dev,context]"
python -m pytest tests/python -q        # < 60s; module invocation so tests.e2e.* imports resolve
mypy ai_pr_review/                      # 124 source files, must be clean
ruff check ai_pr_review/ tests/python/  # E,F,W,I,UP,B,SIM rules
```

## End-to-end test harness

`tests/e2e/` is a deterministic Python harness (replacing the old ~815-line LLM-orchestrated e2e script) that opens throwaway PRs/MRs on the real GitHub/GitLab/Bitbucket test repos, runs the built review container, and verifies posted output with plain code (telemetry JSON and fetched comments/annotations) instead of LLM-transcribed shell output. See `tests/e2e/README.md` for subcommands, exit codes, required env vars, and the checkpoint-before-live-run cost warning: `run`/`preflight` make real, billed API calls. Unit tests for its pure verification logic live in `tests/python/e2e_harness/` and run as part of the normal `python -m pytest tests/python` suite (no network calls, no cost). All three platforms have passed the live e2e run end to end. The GitHub leg uses a separate reviewer identity (`E2E_GITHUB_REVIEWER_TOKEN`, a token of the `tag1infra` account, set 2026-09-28), so GitHub does not downgrade an intended `REQUEST_CHANGES`/`APPROVE` to `COMMENT`. The live run on the v2.26.0 release PR (run 48660502958, 2026-12-10) passed GitHub, GitLab, Bitbucket and `e2e-gate`. If that token is missing, the harness falls back to the seeder token and the GitHub leg fails `verify_event_not_degraded`, which is a platform restriction and not a harness bug. `e2e-gate` is a *required* check on `stable` (it was required on `main` from 2026-09-28 until the `stable` release model, see "Branching and release model" above).

## Deep reference

For detailed implementation internals (findings pipeline, parallel execution, caching, suggestions, suppressions, token accounting, retry/resilience, test architecture, Dockerfile layout), see [docs/architecture-internals.md](docs/architecture-internals.md).

For contributor how-tos (adding an analyzer, agent, language profile, or VCS provider), see [CONTRIBUTING.md](CONTRIBUTING.md).

## Branching and release model

`main` is the trunk. A second long-lived branch, `stable`, always holds the last release. Every PR targets `main`: features, bugfixes and Renovate updates. A release is one PR with head `main` and base `stable`. That PR's diff is everything since the last release, so the one deep review of a release looks at real code. Each release gets one deep review and one live e2e run, and both are enforced.

### Normal work

1. **All PRs target `main`**: `gh pr create --base main`. They get the default quick review and the normal CI checks (`review` and `Python (3.14)`). The live e2e legs do not run. List the fixed issues as `Fixes #N`, which closes them on merge because the PR targets the default branch.
2. **Local review**: the `/comprehensive-review --quick` rule still applies before a push. Run `/ai-pr-review review-full` once on a PR that is large or touches a trust boundary (analyzers, auth, anything that reads the workspace). Batch the pushes, because every push costs review tokens.
3. **The `:dev` image** is built from `main`, so it holds unreleased code. Consumers must pin `@v2` or `@vX.Y.Z`, never `@main`. A consumer on `@main` runs code that had only a quick review.

### Release

1. **Release prep PR into `main`**: version bump, CHANGELOG, `docs/version-history/<tag>.md`, homepage. Run `/comprehensive-review` on it.
2. **Hold `main`**: during the release window, merge nothing else into `main` and pause Renovate automerge. If `main` moves, the per-commit gates run again.
3. **Release PR**: head `main`, base `stable`. Pushes run only the cheap checks.
4. **Deep review once**: `.github/ai-pr-review/policy.yml` routes every PR with base `stable` to the quick policy and requires `deep` through the `ai-pr-review/policy-gate` check. The check shows `action_required` until a deep run passes on the head commit. Comment `/ai-pr-review review-full` on the final commit. Fix findings with normal PRs into `main`, then request one more deep run.
5. **Live e2e once**: queue the release PR in the merge queue on `stable` (group size 1). The `e2e-gate` check passes at once on `pull_request`. It runs the live legs against all three test platforms on the `merge_group` event (`.github/workflows/e2e.yml`, the deterministic harness at `tests/e2e/`, see its README). `scripts/merge_queue_gate.py` allows the live legs only for a same-repository PR into `stable`. A failed run can be re-run with `workflow_dispatch` on `stable`, which reports `e2e-gate (manual)` and cannot satisfy the required check.
6. **Merge with a merge commit** (checkpoint, never squash). `stable` now equals the reviewed `main` head.
7. **Tag the reviewed head commit** (checkpoint). `publish-image.yml` rebuilds the image from the tagged source for both `amd64` and `arm64` and pushes `:X.Y.Z`, `:X.Y`, `:X` and `:latest` (the image tags have no `v` prefix, unlike the git tag). `move-major-tag.yml` then moves `v2` when the tag is a plain `vX.Y.Z`, is the highest release of its major, and is an ancestor of `stable`.
8. **Publish the draft release**: pushing the tag also runs `draft-release.yml`, which creates a *draft* GitHub release with notes taken from `docs/version-history/<tag>.md` (built by `scripts/release_notes.py`). Publishing to the GitHub Marketplace is a checkbox in the release web form only, with no API or `gh` option, so open the draft, tick **Publish this release to the GitHub Marketplace**, choose the categories, and publish. The workflow leaves a release that already exists alone, so a release created by hand is not overwritten.

### Patch release

A fix that must ship while `main` holds unreleased work uses a `hotfix/*` branch cut from `stable`. Open a PR with base `stable` and follow the Release steps from step 4. Afterward merge `stable` into `main`. If `main` holds nothing unreleased, use the normal Release steps.

### Rules and risks

- **`stable` runs the last release's workflows and policy** for `pull_request_target`, so a CI or policy change takes effect on release PRs one release late. Merge such a change into `main` early.
- **The floating `v2` tag** is moved by a deploy key held as a secret of the `major-tag-mover` environment, limited to `v*.*.*` tags. Never add `pull_request` or `pull_request_target` to `move-major-tag.yml`. The workflow does nothing until the repository variable `MAJOR_TAG_MOVER_ENABLED` is `true`.
- **Required checks**: `stable` requires `review`, `Python (3.14)`, `ai-pr-review/policy-gate` and `e2e-gate`. `main` requires `review` and `Python (3.14)`. In the queue, `Python (3.14)` runs for real, the `review` job reports `skipped`, and the `queue-policy-gate` job posts the policy gate on the merge group commit only when the PR head commit already has a successful gate.
- **Residual trust in the queue**: a merge group run uses the workflow file from the merge group commit, so the content being released defines its own workflow. The gate scripts (`scripts/merge_queue_gate.py`) run from the base (`stable`) commit, and the queue must have a group size of 1, which the script checks. A ruleset that binds the required checks to a trusted workflow source would close the rest. The `ai-pr-review/policy-gate` check trusts any workflow that can post as the GitHub Actions app, as `docs/policy.md` already says.
- **Residual trust in the tag mover**: a tag push runs the workflow file of the tagged commit. The controls are the tag rulesets (who can create `v*.*.*` tags) and the `major-tag-mover` environment (limited to `v*.*.*` tags). The decision script runs from `stable`, and the tag is only data. Required reviewers on the environment would add a human approval and remove the automation, so that is a deliberate choice for the maintainers.
- **`main` can break e2e between releases**, because `e2e-gate` no longer runs live on `main` PRs. A regression shows up at the release PR.
- **Unverified until the dry run**: that the merge queue accepts a PR whose head is `main`, and how a private-fork security release (GHSA) flow works with a `stable` base.

This action is consumed via a direct action reference (`@v2` or `@vX.Y.Z`, never `@main`) or as a git submodule. Breaking changes require a version bump and coordinated updates in consuming repos.

## Addressing pull request review findings

When working on well-defined tasks that would benefit from iterative improvement, attempt to use the ralph-loop plugin to iteratively develop and improve the work.  Addressing pull request review findings is a good place to use this.  Use prompts like the following:
/ralph-loop "Please watch the ai-pr-review action and reviews.  Address findings as they are posted.  Reply to the review comments with commit SHAs or a won't fix/false positive reason.  Use the ai-pr-review slash commands whenever possible. Resolve all review threads after they have been addressed and replied to. Output <promise>APPROVED</promise> ONLY when the entire test suite passes and there are no new review processes running or review comments pending." --completion-promise "APPROVED" --max-iterations 15
