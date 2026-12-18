#!/usr/bin/env python3
"""Decide whether a pushed release tag moves the floating major tag (`v2`).

Consumers pin `uses: tag1consulting/ai-pr-review@v2`. After a release tag `vX.Y.Z`
is pushed, `.github/workflows/move-major-tag.yml` moves `vX` to the same commit,
but only when all three guards hold:

  1. The tag is a plain release tag `vX.Y.Z`. A prerelease such as `v2.99.0-rc1`
     does not move anything.
  2. It is the highest release tag of its major version. Re-pushing or creating an
     older tag, for example a patch for an old line, does not move `vX` backward.
  3. The tagged commit is an ancestor of `origin/stable`. A release must come from
     the reviewed branch.

This script only decides. It prints `move=true|false`, `major_tag=vX`, `sha=...` and
`reason=...` as `key=value` lines for `$GITHUB_OUTPUT`, and it never pushes.
A tag that does not parse, or a git error, exits non-zero.

Usage: move_major_tag.py <tag> [--stable-ref origin/stable]
"""

from __future__ import annotations

import re
import subprocess
import sys

_TAG_RE = re.compile(r"^v(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)$")


def parse_release_tag(tag: str) -> tuple[int, int, int] | None:
    """Return (major, minor, patch) for a plain `vX.Y.Z` tag, or None."""
    match = _TAG_RE.match(tag or "")
    if match is None:
        return None
    return int(match["major"]), int(match["minor"]), int(match["patch"])


def highest_release_tag(tags: list[str], major: int) -> str | None:
    """Return the highest plain release tag of a major version, or None."""
    best: tuple[tuple[int, int, int], str] | None = None
    for tag in tags:
        version = parse_release_tag(tag)
        if version is None or version[0] != major:
            continue
        if best is None or version > best[0]:
            best = (version, tag)
    return best[1] if best else None


def decide(tag: str, all_tags: list[str], is_ancestor_of_stable: bool) -> tuple[bool, str]:
    """Return (move, reason). `all_tags` must include `tag` itself."""
    version = parse_release_tag(tag)
    if version is None:
        return False, f"{tag!r} is not a plain vX.Y.Z release tag"
    highest = highest_release_tag(all_tags, version[0])
    if highest != tag:
        return False, f"{tag} is not the highest v{version[0]} release tag (highest is {highest})"
    if not is_ancestor_of_stable:
        return False, f"{tag} is not an ancestor of the stable branch"
    return True, f"{tag} passes all three guards"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    # A fixed argument list (no shell) that runs the `git` program from the runner image.
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def main(argv: list[str]) -> int:
    args = argv[1:]
    stable_ref = "origin/stable"
    if "--stable-ref" in args:
        index = args.index("--stable-ref")
        stable_ref = args[index + 1]
        del args[index : index + 2]
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    tag = args[0]
    version = parse_release_tag(tag)
    if version is None:
        print("move=false")
        print(f"reason={tag!r} is not a plain vX.Y.Z release tag")
        return 0
    sha = _git("rev-parse", f"refs/tags/{tag}^{{commit}}")
    if sha.returncode != 0:
        print(f"ERROR: cannot resolve tag {tag}: {sha.stderr.strip()}", file=sys.stderr)
        return 1
    tags = _git("tag", "--list", "v*")
    if tags.returncode != 0:
        print(f"ERROR: cannot list tags: {tags.stderr.strip()}", file=sys.stderr)
        return 1
    ancestor = _git("merge-base", "--is-ancestor", sha.stdout.strip(), stable_ref)
    if ancestor.returncode not in (0, 1):
        print(f"ERROR: cannot compare with {stable_ref}: {ancestor.stderr.strip()}", file=sys.stderr)
        return 1
    move, reason = decide(tag, tags.stdout.split(), ancestor.returncode == 0)
    print(f"move={'true' if move else 'false'}")
    print(f"major_tag=v{version[0]}")
    print(f"sha={sha.stdout.strip()}")
    print(f"reason={reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
