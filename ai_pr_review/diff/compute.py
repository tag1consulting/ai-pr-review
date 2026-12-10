"""Diff computation — full and incremental git diff, changed-file list."""

from __future__ import annotations

import codecs
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from ai_pr_review.analyzers._env import GIT_SAFE_ARGS, git_env
from ai_pr_review.diff.parse import parse_diff, safe_decode_git_path

logger = logging.getLogger(__name__)


class GitDiffError(RuntimeError):
    """A `git diff`/`git diff --stat` subprocess exited non-zero.

    A non-zero exit with empty stdout is otherwise indistinguishable from a
    genuine "no changes" result -- e.g. when the diff range references
    `origin/<base_ref>` and that ref was never fetched locally (see issue
    #702). Left uncaught, that silently produced an empty changed-files list
    and a "no changed files" skip instead of a visible failure.
    """


@dataclass
class DiffResult:
    diff_text: str
    changed_files: list[str]
    diff_stat: str
    diff_label: str
    base: str
    head: str
    is_incremental: bool
    fallback_reason: str = field(default="")
    # Text files whose content changed but whose diff has no hunks. A review
    # with any such file must not approve (GHSA-7qgj-qpm8-2hfc).
    unreviewed_text_files: list[str] = field(default_factory=list)


# Paths excluded from diff (lockfiles, vendor, generated).
_EXCLUDE_PATTERNS = [
    ":!*lock.json",
    ":!*lock.yaml",
    ":!*.lock",
    ":!*.sum",
    ":!vendor/*",
    ":!node_modules/*",
]


def _resolve_excludes(user_patterns: tuple[str, ...], mode: str) -> list[str]:
    """Merge user-supplied exclude patterns with the built-in defaults.

    Args:
        user_patterns: Glob patterns supplied by the caller (without the ``":!"``
            pathspec prefix — the prefix is added automatically if missing).
        mode: ``"append"`` (default) adds *user_patterns* after the built-in list.
            ``"replace"`` uses *only* user_patterns and drops the built-ins.
            ``"replace"`` with an empty *user_patterns* falls back to the built-ins
            with a warning rather than producing an unfiltered diff silently.

    Returns:
        A list of pathspec-prefixed glob patterns ready to pass to ``git diff``.
    """

    def _normalize(p: str) -> str:
        return p if p.startswith(":!") else f":!{p}"

    normalized = [_normalize(p) for p in user_patterns]

    if mode == "replace":
        if not normalized:
            logger.warning(
                "AI_EXCLUDE_PATTERNS_MODE=replace with no patterns supplied; "
                "falling back to built-in excludes to avoid an unfiltered diff."
            )
            return list(_EXCLUDE_PATTERNS)
        return normalized

    # Default: "append" — built-ins first, then user patterns.
    return list(_EXCLUDE_PATTERNS) + normalized


def _raise_on_git_diff_error(result: subprocess.CompletedProcess[str], range_spec: str) -> None:
    """Raise GitDiffError if a `git diff` subprocess exited non-zero.

    See GitDiffError's docstring: a silent non-zero exit here is what let
    issue #702 masquerade as a genuine "no changes" result.
    """
    if result.returncode != 0:
        raise GitDiffError(
            f"git diff against {range_spec!r} failed (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )


# Pin the output format of every `git diff` the engine runs. The user's git config can change
# it: core.quotePath quotes non-ASCII paths, diff.mnemonicPrefix and diff.noprefix change the
# a/ and b/ prefixes, and diff.relative changes the paths. The diff parser (diff/parse.py) and
# the changed-file list must see the same paths, so all three variants use the same pins.
def _git_base(workspace: str) -> list[str]:
    """The git argv prefix: no repo hook runs and any checkout owner is trusted.

    Every launch also passes ``env=git_env()``, an allowlist-only environment.
    """
    return ["git", *GIT_SAFE_ARGS, "-C", workspace]


_GIT_FORMAT_CONFIG = [
    "-c", "core.quotePath=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.noprefix=false",
    "-c", "diff.relative=false",
]
# The PR must not decide how its own diff is shown (GHSA-7qgj-qpm8-2hfc).
# --no-ext-diff and --no-textconv stop a diff driver from replacing the content.
# --ignore-submodules=none stops a .gitmodules "ignore" setting from hiding a submodule change.
# --text is not used: it prints the raw bytes of real binary files, which are not valid text.
# The .gitattributes file is read from the base ref instead (see _attr_source_args), and a
# text file that still shows no hunks blocks approval (see _unreviewed_text_files).
_DIFF_FORMAT_OPTIONS = [
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--ignore-submodules=none",
]

# `git --attr-source=<tree>` came in git 2.40.
_ATTR_SOURCE_MIN_GIT = (2, 40)


def _git_version(git: list[str]) -> tuple[int, int] | None:
    """The (major, minor) version of git, or None when it cannot be read."""
    result = subprocess.run(
        git + ["version"], capture_output=True, text=True, env=git_env()
    )
    match = re.search(r"(\d+)\.(\d+)", result.stdout or "")
    if result.returncode != 0 or not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _attr_source_args(git: list[str], base_ref: str) -> list[str]:
    """Global git options that read attributes from the base ref, not from the PR.

    A PR can add a .gitattributes file that marks text files as binary. Git then
    shows "Binary files differ" and no content. With ``--attr-source`` git reads
    the attributes from the base tree only. When the base ref has no tree, the
    empty tree is used, so no attributes apply. When git is older than 2.40,
    no option is returned and a warning is logged. The no-hunks check in
    ``_unreviewed_text_files`` then stops an approval.
    """
    version = _git_version(git)
    if version is None or version < _ATTR_SOURCE_MIN_GIT:
        logger.warning(
            "git %s does not support --attr-source. The PR's .gitattributes can change "
            "how the diff is shown. A text file with no hunks blocks approval.",
            ".".join(map(str, version)) if version else "(unknown version)",
        )
        return []
    tree = subprocess.run(
        git + ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base_ref}^{{tree}}"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    oid = tree.stdout.strip() if tree.returncode == 0 else ""
    if not oid:
        empty = subprocess.run(
            git + ["hash-object", "-t", "tree", "--stdin"],
            input="",
            capture_output=True,
            text=True,
            env=git_env(),
        )
        oid = empty.stdout.strip() if empty.returncode == 0 else ""
    if not oid:
        logger.warning("Could not resolve a tree for --attr-source. A text file with no hunks blocks approval.")
        return []
    return [f"--attr-source={oid}"]


# Extensions of files that are binary by nature. A file with one of these
# extensions and content that is not UTF-8 text may show no hunks. Every other
# changed file with no hunks is treated as hidden text. Runnable formats (so, dll,
# dylib, exe, jar, war, ear, class, pyc, wasm, o, a) are left out on purpose: a change to one
# of them is code the reviewers cannot read, so it must not be approved.
_BINARY_EXTENSIONS = frozenset({
    "png", "jpg", "jpeg", "gif", "bmp", "ico", "webp", "tif", "tiff", "avif", "heic",
    "woff", "woff2", "ttf", "otf", "eot",
    "zip", "gz", "tgz", "bz2", "xz", "zst", "7z", "rar", "tar",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods",
    "mp3", "mp4", "wav", "ogg", "webm", "mov", "avi", "flac",
    "sqlite", "db",
})
_TEXT_PROBE_BYTES = 8192


def _blob_head(git: list[str], oid: str) -> bytes | None:
    """The first bytes of blob *oid*, or None when it is empty or cannot be read."""
    with subprocess.Popen(
        git + ["cat-file", "blob", oid],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=git_env(),
    ) as proc:
        assert proc.stdout is not None
        data = proc.stdout.read(_TEXT_PROBE_BYTES)
        proc.kill()
    return data or None


def _blob_size(git: list[str], oid: str) -> int | None:
    """The size of blob *oid* in bytes, or None when it cannot be read."""
    result = subprocess.run(
        git + ["cat-file", "-s", oid], capture_output=True, text=True, env=git_env()
    )
    size = result.stdout.strip()
    return int(size) if result.returncode == 0 and size.isdigit() else None


def _is_utf8_text(data: bytes) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        decoder.decode(data, final=False)
    except UnicodeDecodeError:
        return False
    return True


def _extension(path: str) -> str:
    """The lower-case extension of the file name, or "" when it has none.

    A leading dot is part of the name, so ``.png`` has no extension.
    """
    name = path.rsplit("/", 1)[-1]
    if "." not in name.lstrip("."):
        return ""
    return name.rpartition(".")[2].lower()


def _header_path(line: str) -> str:
    """Best-effort new path from a ``diff --git a/<old> b/<new>`` header line."""
    rest = line[len("diff --git "):]
    path = rest.rsplit(" b/", 1)[-1] if " b/" in rest else rest
    return path.strip().strip('"')


def _unreviewed_text_files(git: list[str], diff_text: str) -> list[str]:
    """Changed files whose content changed but whose diff shows no hunks.

    A file block with an ``index <old>..<new>`` line had its content change.
    When that block has no ``@@`` hunk, git showed it as binary, so the
    reviewers did not see the change. Such a file is safe to skip only when
    its name has a binary extension and its new content is not UTF-8 text.
    Every other file is returned, and the caller must not approve the review.

    A deletion is recognized from the block itself (a ``deleted file mode``
    line or an all-zero new blob id), never from a missing parsed path. When the
    parsed files and the diff blocks do not match one to one, every block is
    judged by its own header and the binary exemption is not used, so a parser
    disagreement cannot hide a file.
    """
    files = parse_diff(diff_text)
    # One entry per "diff --git" block: header path, new blob id, has hunk, is deletion.
    blocks: list[list[object]] = []
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            blocks.append([_header_path(line), "", False, False])
        elif not blocks:
            continue
        elif line.startswith("@@"):
            blocks[-1][2] = True
        elif line.startswith("deleted file mode"):
            blocks[-1][3] = True
        elif not blocks[-1][2] and line.startswith("index ") and ".." in line:
            blocks[-1][1] = line[len("index "):].split("..", 1)[1].split(" ", 1)[0]

    matched = len(files) == len(blocks)
    if not matched:
        logger.warning(
            "diff parser mismatch: %d files and %d blocks. Judging each block by its own header.",
            len(files), len(blocks),
        )

    unreviewed: list[str] = []
    for i, (header, new_oid_obj, has_hunk_obj, deleted_obj) in enumerate(blocks):
        new_oid = str(new_oid_obj)
        if has_hunk_obj or not new_oid or deleted_obj or set(new_oid) == {"0"}:
            continue  # shown, a header-only change, or a deletion
        parsed_path = files[i].new_path if matched else None
        path = parsed_path or str(header) or "<unknown path>"
        if _blob_size(git, new_oid) == 0:
            continue  # an empty file has no hunks and nothing to hide
        if matched and _extension(path) in _BINARY_EXTENSIONS:
            head = _blob_head(git, new_oid)
            if head is not None and not _is_utf8_text(head):
                continue
        unreviewed.append(path)
    return unreviewed


def _diff_variants(
    git: list[str], range_spec: str, excludes: list[str], attr_args: list[str]
) -> tuple[list[str], str, str]:
    """Run the three git-diff variants (names, stat, full text) for range_spec.

    *attr_args* comes from ``_attr_source_args``. It is a required argument so a
    new call site cannot forget it.

    Raises:
        GitDiffError: if any of the three subprocesses exits non-zero (e.g.
            range_spec references a ref that doesn't exist locally).
    """
    git = git + attr_args + _GIT_FORMAT_CONFIG
    changed_result = subprocess.run(
        git + ["diff", *_DIFF_FORMAT_OPTIONS, "--name-only", range_spec] + ["--"] + excludes,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    _raise_on_git_diff_error(changed_result, range_spec)
    # core.quotePath=false still quotes a path that holds a quote, a backslash, or a control character.
    changed_files = [safe_decode_git_path(f) for f in changed_result.stdout.splitlines() if f]

    stat_result = subprocess.run(
        git + ["diff", *_DIFF_FORMAT_OPTIONS, "--stat", range_spec] + ["--"] + excludes,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    _raise_on_git_diff_error(stat_result, range_spec)
    diff_stat = stat_result.stdout.strip().splitlines()[-1] if stat_result.stdout.strip() else ""

    diff_result = subprocess.run(
        git + ["diff", *_DIFF_FORMAT_OPTIONS, range_spec] + ["--"] + excludes,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    _raise_on_git_diff_error(diff_result, range_spec)
    return changed_files, diff_stat, diff_result.stdout


def _is_clean_merge(git: list[str], merge: str) -> bool:
    """True only when *merge* has two parents and its tree is their clean merge.

    A merge commit can carry changes that neither parent has. Its tree then
    differs from the tree that ``git merge-tree --write-tree`` builds from the
    two parents. A conflict, a git error, a git without ``--write-tree``
    (older than 2.38), or more than two parents all count as not clean, so
    the caller reviews the full diff.
    """
    parents = subprocess.run(
        git + ["rev-list", "--parents", "-n", "1", merge],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    ids = parents.stdout.split()
    if parents.returncode != 0 or len(ids) != 3:
        return False
    merged = subprocess.run(
        git + ["merge-tree", "--write-tree", ids[1], ids[2]],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    merged_tree = merged.stdout.split("\n", 1)[0].strip()
    if merged.returncode != 0 or not merged_tree:
        return False
    own = subprocess.run(
        git + ["rev-parse", "--verify", "--quiet", f"{merge}^{{tree}}"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return own.returncode == 0 and own.stdout.strip() == merged_tree


def _replay_divergence(
    git: list[str],
    synthetic_tip: str,
    head_sha: str,
    upstream_tips: list[str],
    excludes: list[str],
) -> list[str]:
    """Files where the real head differs from the replayed tip plus upstream.

    The replay applies only the non-merge commits, one by one. A merge that
    combines two branches can give a different result than that replay (for
    example one branch adds a file and another adds and then deletes it). The
    head must equal the replayed tip merged with the upstream state the merges
    brought in. Any file that differs is a change the filtered diff would hide
    (GHSA-7qgj-qpm8-2hfc). That includes a file upstream also touched, so no
    path is skipped by name. The merge uses the newest upstream tip, which must
    descend from every other one. A git error, a conflict or no such tip counts
    as a divergence, so the caller falls back to the full diff.
    """
    tip = next(
        (
            c
            for c in upstream_tips
            if all(
                subprocess.run(
                    git + ["merge-base", "--is-ancestor", other, c],
                    capture_output=True,
                    env=git_env(),
                ).returncode
                == 0
                for other in upstream_tips
            )
        ),
        None,
    )
    if tip is None:
        return ["<no single newest upstream state>"]
    merged = subprocess.run(
        git + ["merge-tree", "--write-tree", synthetic_tip, tip],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    merged_tree = merged.stdout.split("\n", 1)[0].strip()
    if merged.returncode != 0 or not merged_tree:
        return ["<replay and upstream do not merge cleanly>"]
    differs = subprocess.run(
        git + ["diff", "--ignore-submodules=none", "--name-only", "-z", merged_tree, head_sha, "--"] + excludes,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    if differs.returncode != 0:
        return ["<git error>"]
    return sorted(safe_decode_git_path(f) for f in differs.stdout.split("\0") if f)


def _filtered_diff(
    diff_base: str,
    head_sha: str,
    base_ref: str,
    workspace: str = ".",
    exclude_patterns: list[str] | None = None,
    attr_args: list[str] | None = None,
) -> tuple[list[str] | None, str, str, str]:
    """Filter base-branch merge commits out of diff_base..head_sha.

    Identifies merge commits in diff_base..head_sha whose second parent is
    reachable from origin/<base_ref> (i.e. "merge main into feature" commits).
    Cherry-picks all non-merge commits from the range onto a synthetic branch
    and diffs that against diff_base.

    The replay drops every merge commit, so it is used only when each merge in
    the range is a clean merge of its parents (``_is_clean_merge``). A merge
    with its own changes makes the filter fall back to the full diff.

    Args:
        exclude_patterns: Resolved pathspec patterns to pass to ``git diff``.
            Defaults to ``_EXCLUDE_PATTERNS`` when *None*.
        attr_args: Options from ``_attr_source_args``. Computed here when *None*.

    Returns (changed_files, diff_stat, diff_text, fallback_reason). On success
    or no-op, fallback_reason="" and changed_files/diff_stat/diff_text describe
    the filtered range (changed_files is None on no-op — caller keeps its own).
    On conflict or git error, returns (None, "", "", "<reason>") — the caller
    falls back to a full diff.
    """
    if exclude_patterns is None:
        exclude_patterns = list(_EXCLUDE_PATTERNS)
    git = _git_base(workspace)
    if attr_args is None:
        attr_args = _attr_source_args(git, base_ref)

    # 1. List merge commits in range
    merges_result = subprocess.run(
        git + ["rev-list", "--merges", f"{diff_base}..{head_sha}"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    merges = [m for m in merges_result.stdout.splitlines() if m]
    if not merges:
        return (None, "", "", "")  # no merges — signal no-op

    # 2. Filter to those whose M^2 is reachable from origin/<base_ref>
    origin_base = f"refs/remotes/origin/{base_ref}"
    qualifying: list[str] = []
    upstream_tips: list[str] = []
    for m in merges:
        p2_result = subprocess.run(
            git + ["rev-parse", f"{m}^2"],
            capture_output=True,
            text=True,
            env=git_env(),
        )
        if p2_result.returncode != 0:
            continue
        p2 = p2_result.stdout.strip()
        is_ancestor = subprocess.run(
            git + ["merge-base", "--is-ancestor", p2, origin_base],
            capture_output=True,
            env=git_env(),
        ).returncode == 0
        if is_ancestor:
            qualifying.append(m)
            upstream_tips.append(p2)

    if not qualifying:
        return (None, "", "", "")  # no base-branch merges to filter — signal no-op

    # 2b. The replay below drops every merge commit in the range. That is safe
    # only when no merge adds changes of its own (GHSA-7qgj-qpm8-2hfc).
    for m in merges:
        if not _is_clean_merge(git + attr_args, m):
            reason = (
                f"merge commit {m[:7]} is not a clean merge of its parents, "
                "so it is reviewed in full"
            )
            logger.warning("Merge-commit filter: %s", reason)
            return (None, "", "", reason)

    logger.info(
        "Merge-commit filter: %d upstream merge(s) found; building synthetic branch.",
        len(qualifying),
    )

    # 3. Cherry-pick non-merge commits into a temp worktree
    # Exclude commits reachable from origin/<base_ref> so upstream commits
    # pulled in by the merge are not cherry-picked.
    non_merges_result = subprocess.run(
        git + [
            "rev-list", "--reverse", "--no-merges",
            f"{diff_base}..{head_sha}",
            "--not", f"refs/remotes/origin/{base_ref}",
        ],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    commits = [c for c in non_merges_result.stdout.splitlines() if c]

    with tempfile.TemporaryDirectory(prefix="ai-review-filter-") as tmpdir:
        # Add a temporary worktree rooted at diff_base
        add_wt = subprocess.run(
            git + ["worktree", "add", "--quiet", "--detach", tmpdir, diff_base],
            capture_output=True,
            env=git_env(),
        )
        if add_wt.returncode != 0:
            reason = "could not create git worktree for merge-commit filtering"
            logger.warning("Merge-commit filter: %s", reason)
            return (None, "", "", reason)

        try:
            wt_git = _git_base(tmpdir)
            for c in commits:
                pick = subprocess.run(
                    wt_git + ["cherry-pick", "--no-commit", c],
                    capture_output=True,
                    env=git_env(),
                )
                if pick.returncode != 0:
                    subprocess.run(
                        wt_git + ["cherry-pick", "--abort"],
                        capture_output=True,
                        env=git_env(),
                    )
                    reason = "cherry-pick conflict during merge-commit filtering"
                    logger.warning("Merge-commit filter: %s", reason)
                    return (None, "", "", reason)
                commit_r = subprocess.run(
                    wt_git + [
                        "-c", "user.name=ai-pr-review",
                        "-c", "user.email=ai-pr-review@localhost",
                        "commit", "--no-edit", "--allow-empty", "-C", c,
                    ],
                    capture_output=True,
                    env=git_env(),
                )
                if commit_r.returncode != 0:
                    reason = "cherry-pick commit failed during merge-commit filtering"
                    logger.warning("Merge-commit filter: %s", reason)
                    return (None, "", "", reason)

            # 4. Diff diff_base..synthetic_tip — compute changed_files/diff_stat
            # here too (not just diff_text), and do it before the `finally`
            # below removes the worktree: synthetic_tip only exists in it.
            tip_result = subprocess.run(
                wt_git + ["rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                env=git_env(),
            )
            synthetic_tip = tip_result.stdout.strip()
            if not synthetic_tip or synthetic_tip == diff_base:
                # No commits cherry-picked — return empty diff
                return (None, "", "", "")

            diverged = _replay_divergence(
                git, synthetic_tip, head_sha, upstream_tips, exclude_patterns
            )
            if diverged:
                # File names come from the PR, so the reason carries only a
                # count. The names go to the log, which is not posted.
                reason = (
                    f"the replayed commits differ from the real head in {len(diverged)} "
                    "file(s), so the full diff is reviewed"
                )
                logger.warning("Merge-commit filter: %s: %s", reason, diverged[:5])
                return (None, "", "", reason)

            filtered_range = f"{diff_base}..{synthetic_tip}"
            changed_files, diff_stat, filtered_text = _diff_variants(
                git, filtered_range, exclude_patterns, attr_args
            )
            logger.info(
                "Merge-commit filter: synthetic diff ready (%s..%s).",
                diff_base[:7],
                synthetic_tip[:7],
            )
            return (changed_files, diff_stat, filtered_text, "")
        finally:
            subprocess.run(
                git + ["worktree", "remove", "--force", tmpdir],
                capture_output=True,
                env=git_env(),
            )


def compute_diff(
    base_ref: str,
    head_sha: str,
    *,
    last_reviewed_sha: str = "",
    workspace: str = ".",
    ignore_merge_commits: bool = True,
    review_target: str = "pr",
    exclude_patterns: tuple[str, ...] = (),
    exclude_patterns_mode: str = "append",
) -> DiffResult:
    """Compute a git diff between base and head.

    Uses incremental diff (last_reviewed_sha..head_sha) when a valid
    watermark SHA is provided, falling back to the full PR diff.

    When ignore_merge_commits=True (and review_target != "standalone"), strips
    merge commits that pulled in upstream base-branch changes and diffs only
    the PR author's own commits.  Falls back to the unfiltered diff on conflict.

    Args:
        exclude_patterns: User-supplied git pathspec glob patterns to exclude from
            the diff (e.g. ``("docs/*", "*.generated.go")``). The ``":!"`` prefix
            is added automatically. Interacts with *exclude_patterns_mode*.
        exclude_patterns_mode: ``"append"`` (default) adds *exclude_patterns* to
            the built-in lockfile/vendor excludes. ``"replace"`` uses only
            *exclude_patterns* and drops the built-in list. Providing ``"replace"``
            with an empty *exclude_patterns* logs a warning and falls back to the
            built-ins.

    Raises:
        GitDiffError: if `git diff` against `base_ref` (or the incremental
            watermark) exits non-zero -- e.g. `origin/<base_ref>` was never
            fetched locally. Propagates uncaught rather than being reported
            as an empty, "no changed files" diff.
    """
    excludes = _resolve_excludes(exclude_patterns, exclude_patterns_mode)
    git = _git_base(workspace)
    attr_args = _attr_source_args(git, base_ref)

    # Determine diff base
    incremental = False
    if last_reviewed_sha:
        reachable = (
            subprocess.run(
                git + ["cat-file", "-e", f"{last_reviewed_sha}^{{commit}}"],
                capture_output=True,
                env=git_env(),
            ).returncode
            == 0
        )
        is_ancestor = (
            subprocess.run(
                git + ["merge-base", "--is-ancestor", last_reviewed_sha, head_sha],
                capture_output=True,
                env=git_env(),
            ).returncode
            == 0
        )
        if reachable and is_ancestor:
            diff_base = last_reviewed_sha
            incremental = True
        else:
            diff_base = f"refs/remotes/origin/{base_ref}"
    else:
        diff_base = f"refs/remotes/origin/{base_ref}"

    if incremental:
        range_spec = f"{diff_base}..{head_sha}"
        label = f"incremental ({diff_base[:7]}..{head_sha[:7]})"
    else:
        range_spec = f"{diff_base}...{head_sha}"
        label = f"full ({base_ref}..{head_sha[:7]})"

    changed_files, diff_stat, diff_text = _diff_variants(git, range_spec, excludes, attr_args)
    fallback_reason = ""

    # Optionally filter out upstream base-branch merges
    if ignore_merge_commits and review_target != "standalone":
        filtered_files, filtered_stat, filtered_text, fallback_reason = _filtered_diff(
            diff_base, head_sha, base_ref, workspace, exclude_patterns=excludes,
            attr_args=attr_args,
        )
        if fallback_reason:
            # Filter failed (identity error, real conflict, worktree error, ...).
            # Falling back to the *unfiltered incremental* range is unsafe: it is
            # unbounded by watermark age and can balloon to thousands of lines
            # when last_reviewed_sha is stale (see issue #607). Recompute the
            # full three-dot range instead, which is bounded by the merge-base
            # regardless of how old the watermark is, and re-derive every field
            # of the result from it so changed_files/diff_stat/diff_text/label
            # all describe the same range.
            logger.warning(
                "Merge-commit filter failed (%s); falling back to full diff "
                "(unfiltered incremental range is unbounded).",
                fallback_reason,
            )
            if incremental:
                range_spec = f"refs/remotes/origin/{base_ref}...{head_sha}"
                label = f"full ({base_ref}..{head_sha[:7]})"
                incremental = False
                changed_files, diff_stat, diff_text = _diff_variants(
                    git, range_spec, excludes, attr_args
                )
            # else: already computed the full three-dot range above — no-op.
        elif filtered_files is not None:
            # Successfully filtered — use the filtered range's changed_files
            # and diff_stat too, not just diff_text, so all three describe
            # the same (filtered) range instead of the pre-filter one. Update
            # the label to match: it otherwise still reads "incremental
            # (diff_base..head_sha)" over data describing the synthetic
            # filtered range.
            changed_files = filtered_files
            diff_stat = filtered_stat
            diff_text = filtered_text
            if incremental:
                label = f"incremental, filtered ({diff_base[:7]}..{head_sha[:7]})"
        # filtered_files is None and fallback_reason == "" means no qualifying merges — no-op

    # The guard reads the whole PR range, not only the part since the watermark. A
    # run that saw a hidden file and did not approve moves the watermark past it, and
    # an incremental diff would then no longer hold the file.
    guard_text = diff_text
    if incremental:
        guard_text = _diff_variants(
            git, f"refs/remotes/origin/{base_ref}...{head_sha}", excludes, attr_args
        )[2]
    unreviewed = _unreviewed_text_files(git, guard_text)
    if unreviewed:
        logger.warning(
            "%d changed text file(s) show no hunks in the diff, so the reviewers cannot "
            "see their content. The review will not approve. Files: %s",
            len(unreviewed),
            ", ".join(unreviewed[:20]),
        )

    return DiffResult(
        diff_text=diff_text,
        changed_files=changed_files,
        diff_stat=diff_stat,
        diff_label=label,
        base=base_ref,
        head=head_sha,
        is_incremental=incremental,
        fallback_reason=fallback_reason,
        unreviewed_text_files=unreviewed,
    )
