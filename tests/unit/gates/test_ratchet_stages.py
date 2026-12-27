"""The gate runs every ratchet this repo declares, through the shared runner.

`scripts/run_ratchets.py` runs only the tables marked `enabled = true`, so a
table that is dropped or switched off would leave the gate without a word. The
stage list is pinned here, with each stage's baseline and vendored script.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from fleet_ratchets import run_ratchets

REPO_ROOT = Path(__file__).resolve().parents[3]
FLEET = tomllib.loads((REPO_ROOT / ".fleet.toml").read_text(encoding="utf-8"))
GATE_PS1 = (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")

# The runner's stage order.
STAGES = [
    "static", "comment", "docs", "structure", "instruction", "doc_refs", "dead_code",
    "conventions", "runtime_write", "usage_track", "ux_surface", "design_lint",
    "request_budget", "windows_only", "probe_fake", "port_host", "clean_tree", "personal_data",
    "glossary", "security",
]
def test_every_stage_is_enabled() -> None:
    assert run_ratchets.enabled_stages(REPO_ROOT) == STAGES


def test_every_stage_has_its_baseline() -> None:
    for stage in STAGES:
        table = FLEET[f"{stage}_ratchet"]
        hyphenated = stage.replace("_", "-")
        baseline = table.get("baseline", f".ratchets/{hyphenated}.json")
        assert (REPO_ROOT / baseline).is_file(), stage

def test_the_settings_a_stage_depends_on_are_kept() -> None:
    assert FLEET["shape"] == "webapp-tray"
    assert (REPO_ROOT / FLEET["ux_surface_ratchet"]["map"]).is_file()
    assert "LICENSE" in FLEET["personal_data_ratchet"]["exclude"]
    assert FLEET["probe_fake_ratchet"]["probes"] == [
        "app/webapp/manager.py", "src/runs/process_liveness.py",
    ]


def test_the_gate_runs_the_runner_once_around_the_unit_suite() -> None:
    calls = [ln.strip() for ln in GATE_PS1.splitlines() if ln.lstrip().startswith("& ")]
    assert calls.count("& $python -m fleet_ratchets.run_ratchets --tests $python -m pytest") == 1
    assert not [c for c in calls if "_ratchet.py" in c and "runtime_write" not in c]


def test_the_gate_brackets_the_browser_runs_with_the_runtime_write_probe() -> None:
    snapshot = GATE_PS1.index("fleet_ratchets.runtime_write_ratchet --snapshot")
    browser = GATE_PS1.index("& $python -m pytest @e2eArgs")
    probe = GATE_PS1.index("fleet_ratchets.runtime_write_ratchet --probe")
    assert snapshot < browser < probe
