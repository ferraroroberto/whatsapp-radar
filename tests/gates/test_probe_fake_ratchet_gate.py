"""The gate's probe-fake-ratchet stage, driven end to end against the real script.

Each case copies the vendored `scripts/probe_fake_ratchet.py` into a throwaway git repo and runs
the wrapper on it, so the exit-code mapping is checked against the script's real exits: a faked
probe passes, a probe changed without its test fails and reports the Mac nightly as unverified,
and a missing merge base is NOT CONFIRMED -- never a pass. No network, no scan of this tree.
"""

from __future__ import annotations

import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from scripts import probe_fake_ratchet_gate as gate
from tests.gates.test_runtime_write_ratchet_gate import _run, _stage

REPO_ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git")
TABLE = '[probe_fake_ratchet]\nenabled = true\nprobes = ["probe.py"]\nbase_ref = "base"\n'
PROBE = "def alive() -> bool:\n    return True\n"
CHANGED = "def alive() -> bool:\n    return False\n"
FAKES = 'import probe\n\nPLATFORMS = ["win32", "darwin"]\n'


def _commit(root: Path) -> None:
    _stage(root)
    _run(
        root, GIT or "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "x",
    )


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[Path, Path]:
    """A baselined throwaway repo with a `base` branch: returns (the copied script, its probe)."""
    assert GIT, "git is a prerequisite of the probe-fake ratchet"
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / gate.SCRIPT.name
    shutil.copy(gate.SCRIPT, script)
    # every ratchet loads this sibling to find its baseline in .ratchets/
    shutil.copy(
        gate.SCRIPT.with_name("ratchet_baseline.py"), script.with_name("ratchet_baseline.py"),
    )
    (tmp_path / ".fleet.toml").write_text(TABLE, encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_probe.py").write_text(FAKES, encoding="utf-8")
    _run(tmp_path, GIT or "git", "init", "-q")
    _run(tmp_path, sys.executable, str(script), "--init")
    _commit(tmp_path)
    _run(tmp_path, GIT or "git", "branch", "base")
    return script, probe


def test_a_faked_probe_passes(
    sandbox: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, _probe = sandbox
    assert gate.run(script) == 0
    out = capsys.readouterr().out
    assert out.rstrip().splitlines()[-1].startswith("OK: probe fake ratchet")
    assert "MAC_NIGHTLY" not in out


def test_a_probe_changed_without_its_test_fails_and_leaves_the_mac_unverified(
    sandbox: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, probe = sandbox
    probe.write_text(CHANGED, encoding="utf-8")
    assert gate.run(script) == 1
    out = capsys.readouterr().out
    assert "probe-changed-no-fake" in out
    assert "MAC_NIGHTLY: unverified" in out
    assert out.rstrip().splitlines()[-1].startswith("FAIL: probe fake ratchet")


def test_a_missing_merge_base_is_not_confirmed(
    sandbox: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, _probe = sandbox
    _run(script.parents[1], GIT or "git", "branch", "-D", "base")
    assert gate.run(script) == 1
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last.startswith("FAIL: probe fake ratchet")
    assert "NOT CONFIRMED" in last


def test_the_pre_ship_gate_runs_the_wrapper_once_after_the_windows_only_ratchet() -> None:
    ps1 = (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")
    stages = [ln.strip() for ln in ps1.splitlines() if ln.lstrip().startswith("& ")]
    assert stages.count("& $python -m scripts.probe_fake_ratchet_gate") == 1
    wrapper = stages.index("& $python -m scripts.probe_fake_ratchet_gate")
    assert stages.index("& $python -m scripts.windows_only_ratchet_gate") < wrapper


def test_the_ratchet_is_enabled_with_a_committed_baseline_and_vendored() -> None:
    fleet = tomllib.loads((REPO_ROOT / ".fleet.toml").read_text(encoding="utf-8"))
    table = fleet["probe_fake_ratchet"]
    assert table["enabled"] is True
    assert table["probes"] == ["app/webapp/manager.py", "src/process_liveness.py"]
    assert (REPO_ROOT / ".ratchets" / "probe-fake.json").is_file()
    assert fleet["vendored"]["probe_fake_ratchet"]["dest"] == "scripts/probe_fake_ratchet.py"
    assert gate.SCRIPT.is_file()
