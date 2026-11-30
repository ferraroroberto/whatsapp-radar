"""The gate's personal-data stage, driven end to end against the real script.

Each case copies the vendored `scripts/personal_data_ratchet.py` into a throwaway git repo and
runs the wrapper on it, so the exit-code mapping is checked against the script's real exits: a
clean tree passes, a planted term fails without being quoted, and a machine with no term list is
NOT CONFIRMED -- never a pass. Every term and handle here is invented; the machine's own term
list is never read.
"""

from __future__ import annotations

import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from scripts import personal_data_ratchet_gate as gate
from tests.gates.test_runtime_write_ratchet_gate import _run, _stage

REPO_ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git")
TABLE = '[personal_data_ratchet]\nenabled = true\nexclude = ["LICENSE"]\n'
TERM = "Zzyzx Placeholder"
TERMS = (
    f'names = ["{TERM}"]\nhandles = ["invented-handle"]\n'
    "emails = []\ndomains = []\napps = []\n"
)


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A baselined throwaway repo with its own term list: (the copied script, a tracked file)."""
    assert GIT, "git is a prerequisite of the personal-data ratchet"
    terms = tmp_path / "terms.toml"  # outside the repo: a committable term list is refused
    terms.write_text(TERMS, encoding="utf-8")
    monkeypatch.setenv("PERSONAL_DATA_TERMS", str(terms))
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts" / gate.SCRIPT.name
    shutil.copy(gate.SCRIPT, script)
    # every ratchet loads this sibling to find its baseline in .ratchets/
    shutil.copy(
        gate.SCRIPT.with_name("ratchet_baseline.py"), script.with_name("ratchet_baseline.py"),
    )
    (root / ".fleet.toml").write_text(TABLE, encoding="utf-8")
    tracked = root / "notes.md"
    tracked.write_text("School Parents Group\n", encoding="utf-8")
    _run(root, GIT or "git", "init", "-q")
    _run(root, sys.executable, str(script), "--init")
    _stage(root)
    return script, tracked


def test_a_tree_within_its_baseline_passes(
    sandbox: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, _tracked = sandbox
    assert gate.run(script) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1].startswith("OK: personal data ratchet")


def test_a_new_finding_fails_by_file_line_and_rule_without_quoting_it(
    sandbox: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    script, tracked = sandbox
    tracked.write_text(f"School Parents Group\n{TERM}\n", encoding="utf-8")
    assert gate.run(script) == 1
    out = capsys.readouterr().out
    assert "notes.md:2: [term-name]" in out
    assert TERM not in out
    assert out.rstrip().splitlines()[-1].startswith("FAIL: personal data ratchet")


def test_no_term_list_is_not_confirmed(
    sandbox: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script, _tracked = sandbox
    monkeypatch.setenv("PERSONAL_DATA_TERMS", str(script.parents[2] / "absent.toml"))
    assert gate.run(script) == 1
    out = capsys.readouterr().out
    assert "term-name: unknown" in out
    last = out.rstrip().splitlines()[-1]
    assert last.startswith("FAIL: personal data ratchet")
    assert "NOT CONFIRMED" in last


def test_the_gate_script_runs_the_wrapper_once() -> None:
    ps1 = (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")
    stages = [ln.strip() for ln in ps1.splitlines() if ln.lstrip().startswith("& ")]
    assert stages.count("& $python -m scripts.personal_data_ratchet_gate") == 1


def test_the_ratchet_is_enabled_with_a_committed_baseline_and_vendored() -> None:
    fleet = tomllib.loads((REPO_ROOT / ".fleet.toml").read_text(encoding="utf-8"))
    table = fleet["personal_data_ratchet"]
    assert table["enabled"] is True
    assert "LICENSE" in table["exclude"]
    assert (REPO_ROOT / table["baseline"]).is_file()
    assert fleet["vendored"]["personal_data_ratchet"]["dest"] == "scripts/personal_data_ratchet.py"
    assert gate.SCRIPT.is_file()
