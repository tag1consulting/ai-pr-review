#!/usr/bin/env python3
"""CI glue for the GitHub merge queue on `stable`. Not engine code.

A release is one pull request with head `main` and base `stable`. The pull request
event passes the `e2e-gate` check at once. The paid live e2e legs run once, when the
PR sits in the merge queue (a `merge_group` event). Two required checks also need an
answer for the merge group commit, because a required check that never reports on it
stalls the queue:

  eligibility   Decide whether a queue entry may run the live legs.
  policy-gate   Post `ai-pr-review/policy-gate` on the merge group commit, but only
                when the same check already has a success from the GitHub Actions
                app on the pull request head commit. The queue never skips the
                deep-review requirement this way.

Both subcommands read their input from environment variables and fail closed: any
error, or any unexpected input, exits non-zero and prints no `eligible=true`. A queue
entry into `stable` that is not eligible exits non-zero too, so the `e2e-gate` check
fails for it. It never passes at once.

The queue must run with a group size of 1. Both subcommands check that the merge group
commit is a single merge of the queued PR head onto the base commit. A batch of several
PRs, where only the last one is named in the queue ref, fails the check.

The workflows run this script from the base (`stable`) commit, not from the merge group
commit, so the content being released cannot change the rule that gates it. The workflow
file itself still comes from the merge group commit. A ruleset that binds the required
checks to a trusted workflow source is the only full fix, see CLAUDE.md.

Environment:
  GH_TOKEN, REPO (owner/name), and the `merge_group` payload values BASE_REF, HEAD_REF,
  BASE_SHA and HEAD_SHA (the merge group head commit).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any

TARGET_BRANCH = "stable"
GATE_NAME = "ai-pr-review/policy-gate"
# GitHub names a queue branch `gh-readonly-queue/<base branch>/pr-<number>-<sha>`.
# The merge_group payload gives it as `refs/heads/<that name>`.
_QUEUE_REF_RE = re.compile(r"^(?:refs/heads/)?gh-readonly-queue/(?P<base>.+)/pr-(?P<pr>[0-9]+)-(?P<sha>[0-9a-f]{40})$")


def parse_queue_ref(head_ref: str) -> tuple[str, int] | None:
    """Return (base branch, PR number) from a merge queue head ref, or None."""
    match = _QUEUE_REF_RE.match(head_ref or "")
    if match is None:
        return None
    return match["base"], int(match["pr"])


def evaluate_queue_entry(base_ref: str, head_ref: str, pr: dict[str, Any], repo: str) -> tuple[bool, str]:
    """Decide whether a queue entry may run the live legs. Return (eligible, reason).

    The entry must target the target branch, its ref must name the same PR number as
    `pr`, and the PR head must be in this repository. A queued fork PR would run its
    code with the repository secrets, so it is refused.
    """
    if base_ref != f"refs/heads/{TARGET_BRANCH}":
        return False, f"base is {base_ref!r}, not {TARGET_BRANCH!r}"
    parsed = parse_queue_ref(head_ref)
    if parsed is None:
        return False, f"cannot read the merge queue ref {head_ref!r}"
    queue_base, number = parsed
    if queue_base != TARGET_BRANCH:
        return False, f"queue ref base is {queue_base!r}"
    if pr.get("number") != number:
        return False, "PR number does not match the queue ref"
    if (pr.get("base") or {}).get("ref") != TARGET_BRANCH:
        return False, "PR base is not the target branch"
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if head_repo != repo:
        return False, f"PR head repository is {head_repo!r}, not {repo!r}"
    return True, "queue entry for a same-repository PR into the target branch"


def is_single_pr_entry(commit: dict[str, Any], base_sha: str, pr_head_sha: str) -> tuple[bool, str]:
    """True when the merge group commit is one merge of the PR head onto the base commit.

    With a group size of 1 and the merge method `merge`, the queue commit has two
    parents: the base commit and the PR head commit. A batch of several PRs does not
    look like this, because the first parent is then the previous entry.
    """
    parents = [p.get("sha") for p in commit.get("parents", [])]
    if parents != [base_sha, pr_head_sha]:
        return False, "the merge group commit is not one merge of the queued PR onto the base commit (group size must be 1)"
    return True, "the merge group commit is one merge of the queued PR onto the base commit"


def gate_satisfied(check_runs: list[dict[str, Any]]) -> bool:
    """True when a completed `success` from the GitHub Actions app exists for the gate."""
    for run in check_runs:
        app = run.get("app") or {}
        if (
            run.get("name") == GATE_NAME
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and app.get("slug") == "github-actions"
        ):
            return True
    return False


def _gh_json(*args: str) -> Any:
    # A fixed argument list (no shell) that runs the `gh` program from the runner image.
    proc = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def _require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"ERROR: environment variable {name} is empty")
    return value


def _single_entry_check(repo: str, base_sha: str, head_sha: str, pr_head_sha: str) -> tuple[bool, str]:
    if not (re.fullmatch(r"[0-9a-f]{40}", base_sha) and re.fullmatch(r"[0-9a-f]{40}", head_sha)):
        return False, "BASE_SHA or HEAD_SHA is not a full commit id"
    commit = _gh_json(f"repos/{repo}/commits/{head_sha}")
    return is_single_pr_entry(commit, base_sha, pr_head_sha)


def cmd_eligibility() -> int:
    repo, base_ref, head_ref = _require_env("REPO"), _require_env("BASE_REF"), _require_env("HEAD_REF")
    base_sha, head_sha = _require_env("BASE_SHA"), _require_env("HEAD_SHA")
    parsed = parse_queue_ref(head_ref)
    if parsed is None:
        print(f"ERROR: cannot read the merge queue ref {head_ref!r}", file=sys.stderr)
        return 1
    pr = _gh_json(f"repos/{repo}/pulls/{parsed[1]}")
    eligible, reason = evaluate_queue_entry(base_ref, head_ref, pr, repo)
    if eligible:
        eligible, reason = _single_entry_check(repo, base_sha, head_sha, (pr.get("head") or {}).get("sha", ""))
    print(reason, file=sys.stderr)
    print(f"eligible={'true' if eligible else 'false'}")
    print(f"pr_number={parsed[1]}")
    print(f"pr_head_sha={(pr.get('head') or {}).get('sha', '')}")
    # An entry into the target branch that cannot be trusted must fail the gate,
    # not pass it. An entry into any other branch is simply not a release.
    return 0 if eligible or base_ref != f"refs/heads/{TARGET_BRANCH}" else 1


def cmd_policy_gate() -> int:
    repo, head_ref = _require_env("REPO"), _require_env("HEAD_REF")
    base_sha, merge_sha = _require_env("BASE_SHA"), _require_env("HEAD_SHA")
    parsed = parse_queue_ref(head_ref)
    if parsed is None:
        print(f"ERROR: cannot read the merge queue ref {head_ref!r}", file=sys.stderr)
        return 1
    pr = _gh_json(f"repos/{repo}/pulls/{parsed[1]}")
    pr_sha = (pr.get("head") or {}).get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", pr_sha):
        print("ERROR: the PR head commit is not a full SHA", file=sys.stderr)
        return 1
    single, single_reason = _single_entry_check(repo, base_sha, merge_sha, pr_sha)
    runs = _gh_json(f"repos/{repo}/commits/{pr_sha}/check-runs?check_name=ai-pr-review%2Fpolicy-gate&filter=all&per_page=100")
    satisfied = single and gate_satisfied(runs.get("check_runs", []))
    conclusion = "success" if satisfied else "failure"
    summary = (
        f"The pull request head commit {pr_sha[:7]} has a successful {GATE_NAME} check."
        if satisfied
        else (
            single_reason
            if not single
            else f"The pull request head commit {pr_sha[:7]} has no successful {GATE_NAME} check. "
            "Run `/ai-pr-review review-full` on it, then queue the pull request again."
        )
    )
    # A fixed argument list (no shell). Only the repository name, the commit ids and the
    # summary text vary, and they are passed as separate arguments.
    subprocess.run(
        [
            "gh", "api", "-X", "POST", f"repos/{repo}/check-runs",
            "-f", f"name={GATE_NAME}",
            "-f", f"head_sha={merge_sha}",
            "-f", "status=completed",
            "-f", f"conclusion={conclusion}",
            "-f", "output[title]=Merge queue policy gate",
            "-f", f"output[summary]={summary}",
        ],
        check=True,
        capture_output=True,
    )
    print(f"policy-gate on {merge_sha[:7]}: {conclusion}", file=sys.stderr)
    return 0 if satisfied else 1


def main(argv: list[str]) -> int:
    commands = {"eligibility": cmd_eligibility, "policy-gate": cmd_policy_gate}
    if len(argv) != 2 or argv[1] not in commands:
        print(__doc__, file=sys.stderr)
        return 2
    return commands[argv[1]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
