"""The gate keeps the e2e JUnit report inside the tree it runs from.

A linked worktree's gate run must never write into the primary checkout, which
another session or the live webapp owns. The timing block in the gate (between
the `e2e-timing` markers) is run for real inside a throwaway repository with a
linked worktree: no browser, no webapp, and nothing written outside it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.no_window import NO_WINDOW

REPO_ROOT = Path(__file__).resolve().parents[3]
GATE = REPO_ROOT / "scripts" / "verify-before-ship.ps1"
POWERSHELL = Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
REPORT = "data/logs/e2e-junit.xml"

pytestmark = [
    pytest.mark.windows_only,
    pytest.mark.skipif(
        sys.platform != "win32" or not POWERSHELL.is_file(),
        reason="the gate is a Windows PowerShell script",
    ),
]


def _env() -> dict[str, str]:
    # A caller's GIT_DIR (a hook, say) would point git at the real repository.
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd, env=_env(), check=True, capture_output=True,
        stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=60,
    )


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path]:
    """A primary checkout and one linked worktree of it."""
    primary, linked = tmp_path / "primary", tmp_path / "linked"
    primary.mkdir()
    _git(primary, "init", "-q")
    # An orphan worktree needs no commit, so no commit hook of this machine runs.
    _git(primary, "worktree", "add", "-q", "--orphan", "-b", "linked", str(linked))
    return primary, linked


def _run_timing_block(checkout: Path) -> str:
    """Run the gate's timing block from `checkout`, then its publish helper if one is left."""
    gate = GATE.read_text(encoding="utf-8").replace("\r\n", "\n")
    block = re.search(r"# e2e-timing:begin\n(.*?)# e2e-timing:end", gate, re.DOTALL)
    assert block, "the gate lost its e2e-timing block"
    # The gate passes $e2eJunit to pytest as `--junitxml=`, which resolves it
    # against the working directory, so the block must give a relative path.
    script = (
        '$ErrorActionPreference = "Stop"\n'
        f"{block.group(1)}\n"
        "if ([IO.Path]::IsPathRooted($e2eJunit)) { throw 'the report path is not relative' }\n"
        "if (Get-Command Publish-E2eJunit -ErrorAction Ignore) {\n"
        "    Publish-E2eJunit $e2eJunit\n"
        "}\n"
    )
    run = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=checkout, env=_env(), capture_output=True, text=True, encoding="utf-8",
        errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
        timeout=120, check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def test_a_linked_worktrees_report_never_reaches_the_primary(
    checkouts: tuple[Path, Path],
) -> None:
    primary, linked = checkouts
    report = linked / REPORT
    report.parent.mkdir(parents=True)
    report.write_text("new", encoding="utf-8")
    _run_timing_block(linked)
    assert report.read_text(encoding="utf-8") == "new"
    assert not (primary / "data").exists()


def test_a_worktree_run_leaves_an_existing_primary_report_alone(
    checkouts: tuple[Path, Path],
) -> None:
    primary, linked = checkouts
    old = primary / REPORT
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    report = linked / REPORT
    report.parent.mkdir(parents=True)
    report.write_text("new", encoding="utf-8")
    _run_timing_block(linked)
    assert old.read_text(encoding="utf-8") == "old"
    assert [p.name for p in old.parent.iterdir()] == ["e2e-junit.xml"]
