"""Unit tests for .github/scripts/next_version.py (loaded by path: it is not a package)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "next_version.py"
_spec = importlib.util.spec_from_file_location("next_version", _SCRIPT)
nv = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(nv)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("subject", "body", "deps", "expected"),
    [
        ("feat: add x (#1)", "", "none", "minor"),
        ("feat(ui): add x (#1)", "", "none", "minor"),
        ("fix: y (#2)", "", "none", "patch"),
        ("perf(db): faster (#3)", "", "none", "patch"),
        ("revert: undo (#4)", "", "none", "patch"),
        ("deps(security): bump orjson (#5)", "", "none", "patch"),
        ("deps: bump the group (#6)", "", "none", "none"),
        ("deps: bump the group (#6)", "", "patch", "patch"),
        ("deps(docker): bump postgres (#7)", "", "patch", "patch"),
        ("ci: bump actions (#8)", "", "patch", "none"),
        ("chore: tidy (#9)", "", "none", "none"),
        ("docs: readme (#10)", "", "none", "none"),
        ("feat!: drop api (#11)", "", "none", "major"),
        ("fix: y (#12)", "BREAKING CHANGE: config renamed", "none", "major"),
        ("Merge pull request #13 from x/y", "", "none", "none"),
        ("Add a thing without a type", "", "none", "none"),
    ],
)
def test_classify(subject: str, body: str, deps: str, expected: str) -> None:
    assert nv.classify(subject, body, deps) == expected


@pytest.mark.parametrize(
    ("version", "level", "expected"),
    [
        ((1, 2, 3), "patch", (1, 2, 4)),
        ((1, 2, 3), "minor", (1, 3, 0)),
        ((1, 2, 3), "major", (2, 0, 0)),
        ((0, 4, 1), "major", (0, 5, 0)),  # pre-1.0: breaking moves the minor
        ((0, 4, 1), "minor", (0, 5, 0)),
    ],
)
def test_bump(version: tuple[int, int, int], level: str, expected: tuple[int, int, int]) -> None:
    assert nv.bump(version, level) == expected


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def _commit(repo: Path, subject: str) -> None:
    _git(repo, "commit", "-q", "--allow-empty", "-m", subject)


def _run(repo: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> dict[str, str]:
    assert nv.main(["--repo", str(repo), *extra]) == 0
    return dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())


def test_no_tag_uses_initial(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit(repo, "feat: first")
    out = _run(repo, capsys, "--initial", "0.7.4")
    assert out == {"current": "", "next": "0.7.4", "bump": "initial"}


def test_no_tag_without_initial_is_an_error(repo: Path) -> None:
    _commit(repo, "feat: first")
    assert nv.main(["--repo", str(repo)]) == 2


def test_highest_bump_wins(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit(repo, "feat: first")
    _git(repo, "tag", "v1.4.2")
    for s in ("fix: a (#1)", "feat: b (#2)", "chore: c (#3)"):
        _commit(repo, s)
    assert _run(repo, capsys)["next"] == "1.5.0"


def test_only_non_releasable_commits_means_no_release(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "feat: first")
    _git(repo, "tag", "v1.0.0")
    for s in ("ci: x (#1)", "deps: y (#2)", "docs: z (#3)"):
        _commit(repo, s)
    assert _run(repo, capsys) == {"current": "1.0.0", "next": "", "bump": "none"}


def test_deps_release_a_patch_when_enabled(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit(repo, "feat: first")
    _git(repo, "tag", "v1.0.0")
    _commit(repo, "deps: bump (#1)")
    assert _run(repo, capsys, "--deps-bump", "patch")["next"] == "1.0.1"


def test_latest_semver_tag_is_used_not_the_latest_created(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "feat: first")
    _git(repo, "tag", "v1.10.0")
    _git(repo, "tag", "v1.9.0")  # lexical order would pick this one
    _commit(repo, "fix: a (#1)")
    assert _run(repo, capsys)["current"] == "1.10.0"
