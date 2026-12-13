"""The gate runs every ratchet this repo declares, through the shared runner.

`scripts/run_ratchets.py` runs only the tables marked `enabled = true`, so a
table that is dropped or switched off would leave the gate without a word. The
stage list is pinned here, with each stage's baseline and vendored script.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from scripts import run_ratchets

REPO_ROOT = Path(__file__).resolve().parents[2]
FLEET = tomllib.loads((REPO_ROOT / ".fleet.toml").read_text(encoding="utf-8"))
GATE_PS1 = (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")

# The runner's stage order.
STAGES = [
    "static", "comment", "docs", "structure", "instruction", "doc_refs", "dead_code",
    "conventions", "runtime_write", "usage_track", "ux_surface", "design_lint",
    "request_budget", "windows_only", "probe_fake", "personal_data", "glossary", "security",
]
# Modules a stage loads from beside itself.
SIBLINGS = [
    "runtime_write_resolve", "usage_track_scan", "ux_surface_map", "request_budget_scan",
]


def test_every_stage_is_enabled() -> None:
    assert run_ratchets.enabled_stages(REPO_ROOT) == STAGES


def test_every_stage_has_its_baseline_and_vendored_script() -> None:
    for stage in STAGES:
        table = FLEET[f"{stage}_ratchet"]
        hyphenated = stage.replace("_", "-")
        baseline = table.get("baseline", f".ratchets/{hyphenated}.json")
        assert (REPO_ROOT / baseline).is_file(), stage
        dest = FLEET["vendored"][f"{stage}_ratchet"]["dest"]
        assert dest == f"scripts/{stage}_ratchet.py"
        assert (REPO_ROOT / dest).is_file(), stage
    for name in SIBLINGS:
        dest = FLEET["vendored"][name]["dest"]
        assert dest == f"scripts/{name}.py"
        assert (REPO_ROOT / dest).is_file(), name


def test_the_settings_a_stage_depends_on_are_kept() -> None:
    assert FLEET["shape"] == "webapp-tray"
    assert (REPO_ROOT / FLEET["ux_surface_ratchet"]["map"]).is_file()
    assert "LICENSE" in FLEET["personal_data_ratchet"]["exclude"]
    assert FLEET["probe_fake_ratchet"]["probes"] == [
        "app/webapp/manager.py", "src/process_liveness.py",
    ]


def test_a_stage_that_cannot_run_is_not_confirmed(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "static_ratchet.py"
    script.write_text("raise SystemExit(3)\n", encoding="utf-8")
    (tmp_path / ".fleet.toml").write_text("[static_ratchet]\nenabled = true\n", encoding="utf-8")
    assert run_ratchets.run(tmp_path, None, 60) == run_ratchets.EXIT_NOT_CONFIRMED


def test_the_gate_runs_the_runner_once_around_the_unit_suite() -> None:
    calls = [ln.strip() for ln in GATE_PS1.splitlines() if ln.lstrip().startswith("& ")]
    assert calls.count("& $python scripts/run_ratchets.py --tests $python -m pytest") == 1
    assert not [c for c in calls if "_ratchet.py" in c and "runtime_write" not in c]


def test_the_gate_brackets_the_browser_runs_with_the_runtime_write_probe() -> None:
    snapshot = GATE_PS1.index("runtime_write_ratchet.py --snapshot")
    browser = GATE_PS1.index("& $python -m pytest @e2eArgs")
    probe = GATE_PS1.index("runtime_write_ratchet.py --probe")
    assert snapshot < browser < probe
