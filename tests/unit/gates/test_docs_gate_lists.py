"""The docs agents follow name the ratchet runner the gate calls.

`CLAUDE.md` and `README.md` each carry the gate command list; an agent that follows one
alone skips every ratchet if the runner is missing from it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER = "fleet_ratchets.run_ratchets"


def test_the_gate_script_calls_the_runner() -> None:
    assert RUNNER in (REPO_ROOT / "scripts" / "verify-before-ship.ps1").read_text(encoding="utf-8")


@pytest.mark.parametrize("doc", ["CLAUDE.md", "README.md"])
def test_doc_names_the_runner(doc: str) -> None:
    text = (REPO_ROOT / doc).read_text(encoding="utf-8").replace("\\", "/")
    assert RUNNER in text, f"{doc} does not name {RUNNER}"
