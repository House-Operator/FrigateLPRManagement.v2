"""Compute the next semantic version from the squash-merge commit subjects on main.

Every change reaches main as a squash-merged PR whose subject is the PR title, so
the Conventional Commit type in the subject decides the bump:

  breaking (`type!:` or a `BREAKING CHANGE:` footer)  -> major (minor while < 1.0.0)
  feat                                                 -> minor
  fix, perf, revert, security, deps(security)          -> patch
  deps / deps(docker) (only with --deps-bump patch)    -> patch
  everything else (ci, chore, docs, test, build, ...)  -> no release

No tag yet: the first release is `--initial` (the version the repo already declares).
Prints `current`, `next` and `bump` as KEY=VALUE lines (appended to $GITHUB_OUTPUT
when set). `next` is empty when nothing releasable has landed since the last tag.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SUBJECT = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s")
PATCH_TYPES = {"fix", "perf", "revert", "security"}
RANK = {"none": 0, "patch": 1, "minor": 2, "major": 3}


def classify(subject: str, body: str = "", deps_bump: str = "none") -> str:
    """Bump level for one commit: none | patch | minor | major."""
    m = SUBJECT.match(subject)
    if not m:
        return "none"
    kind = m["type"].lower()
    scope = (m["scope"] or "").lower()
    if m["bang"] or re.search(r"^BREAKING[ -]CHANGE:", body, re.MULTILINE):
        return "major"
    if kind == "feat":
        return "minor"
    if kind in PATCH_TYPES or (kind == "deps" and scope == "security"):
        return "patch"
    if kind == "deps" and deps_bump == "patch":
        return "patch"
    return "none"


def bump(version: tuple[int, int, int], level: str) -> tuple[int, int, int]:
    major, minor, patch = version
    if level == "major":
        # 0.y.z: a breaking change moves the minor, the 1.0.0 jump is a human decision.
        return (major, minor + 1, 0) if major == 0 else (major + 1, 0, 0)
    if level == "minor":
        return (major, minor + 1, 0)
    return (major, minor, patch + 1)


def git(*args: str, cwd: str) -> str:
    # `git` from PATH on the runner; every argument is a literal or a tag name we listed.
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def last_tag(cwd: str, prefix: str) -> str | None:
    tags = git(
        "tag",
        "--list",
        f"{prefix}[0-9]*",
        "--sort=-v:refname",
        "--merged",
        "HEAD",
        cwd=cwd,
    ).split()
    return next((t for t in tags if SEMVER.match(t.removeprefix(prefix))), None)


def commits_since(tag: str | None, cwd: str) -> list[tuple[str, str]]:
    rng = f"{tag}..HEAD" if tag else "HEAD"
    raw = git("log", "--first-parent", "--format=%s%x1f%b%x1e", rng, cwd=cwd)
    out = []
    for rec in raw.split("\x1e"):
        if rec.strip():
            subject, _, body = rec.partition("\x1f")
            out.append((subject.strip(), body))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--repo", default=".")
    ap.add_argument("--prefix", default="v")
    ap.add_argument(
        "--initial",
        help="first version to release when the repo has no tag yet (e.g. 0.7.4)",
    )
    ap.add_argument(
        "--deps-bump",
        choices=["none", "patch"],
        default="none",
        help="'patch': deps/deps(docker) PRs release a patch (apps that ship their dependencies)",
    )
    args = ap.parse_args(argv)

    tag = last_tag(args.repo, args.prefix)
    if tag is None:
        if not args.initial or not SEMVER.match(args.initial):
            print("no release tag yet and no valid --initial version", file=sys.stderr)
            return 2
        current, nxt, level = "", args.initial.removeprefix("v"), "initial"
    else:
        current = tag.removeprefix(args.prefix)
        level = max(
            (classify(s, b, args.deps_bump) for s, b in commits_since(tag, args.repo)),
            key=RANK.__getitem__,
            default="none",
        )
        nxt = (
            ""
            if level == "none"
            else ".".join(map(str, bump(tuple(map(int, current.split("."))), level)))
        )  # type: ignore[arg-type]

    lines = [f"current={current}", f"next={nxt}", f"bump={level}"]
    print("\n".join(lines))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
