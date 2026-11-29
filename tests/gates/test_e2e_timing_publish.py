"""The gate copies a green full-tier e2e JUnit report to the primary checkout.

A linked worktree is removed after its PR, so a report left inside it is a
timing source the audit never sees. The helper block in the gate (between the
`e2e-timing` markers) is run for real inside a throwaway repository with a
linked worktree: no browser, no webapp, and nothing written outside it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.subprocess_flags import NO_WINDOW

REPO_ROOT = Path(__file__).resolve().parents[2]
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
    # A caller's GIT_DIR (a hook, say) would point git at the real repository,
    # and its publish switch would decide the outcome.
    return {
        k: v for k, v in os.environ.items()
        if not k.startswith("GIT_") and k != "E2E_JUNIT_PUBLISH"
    }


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


def _publish(checkout: Path, publish_env: str | None = None) -> str:
    gate = GATE.read_text(encoding="utf-8").replace("\r\n", "\n")
    block = re.search(r"# e2e-timing:begin\n(.*?)# e2e-timing:end", gate, re.DOTALL)
    assert block, "the gate lost its e2e-timing block"
    env = _env()
    if publish_env is not None:
        env["E2E_JUNIT_PUBLISH"] = publish_env
    script = f'$ErrorActionPreference = "Stop"\n{block.group(1)}\nPublish-E2eJunit $e2eJunit\n'
    run = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=checkout, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
        timeout=120, check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def _write_report(checkout: Path, body: str) -> None:
    report = checkout / REPORT
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(body, encoding="utf-8")


def test_a_linked_worktrees_report_replaces_the_primarys(
    checkouts: tuple[Path, Path],
) -> None:
    primary, linked = checkouts
    _write_report(primary, "old")
    _write_report(linked, "new")
    _publish(linked)
    assert (primary / REPORT).read_text(encoding="utf-8") == "new"
    assert [p.name for p in (primary / REPORT).parent.iterdir()] == ["e2e-junit.xml"]


def test_publish_switched_off_keeps_the_report_local(
    checkouts: tuple[Path, Path],
) -> None:
    primary, linked = checkouts
    _write_report(linked, "new")
    _publish(linked, publish_env="0")
    assert not (primary / REPORT).exists()


def test_a_copy_that_cannot_be_made_warns_and_does_not_fail(
    checkouts: tuple[Path, Path],
) -> None:
    _, linked = checkouts
    out = _publish(linked)  # no report was written
    assert "[WARN] e2e timing not copied" in out
