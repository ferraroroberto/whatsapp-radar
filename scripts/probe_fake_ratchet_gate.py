r"""Gate stage for the probe-fake ratchet: run the vendored script, label its exit code.

    & .\.venv\Scripts\python.exe -m scripts.probe_fake_ratchet_gate

The vendored `scripts/probe_fake_ratchet.py` is never edited here. This wrapper maps its exits onto
the gate: only 0 passes. Exit 3 (git unusable, no merge base with `origin/main`, a file that cannot
be read or parsed) means the probes were not fully checked, so it fails as NOT CONFIRMED instead of
reading as a pass or a skip. The script's `MAC_NIGHTLY: unverified` line is echoed with the rest of
its output. The shared mapping lives in `static_ratchet_gate`.
"""

from __future__ import annotations

import sys
from pathlib import Path

from scripts.static_ratchet_gate import (
    EXIT_CONFIG,
    EXIT_NEW,
    EXIT_NOT_CONFIRMED,
    REPO_ROOT,
    run_ratchet,
)

SCRIPT = REPO_ROOT / "scripts" / "probe_fake_ratchet.py"

_PASS_LABEL = "every declared probe has its per-platform fakes"
_FAIL_LABELS = {
    EXIT_NEW: "a probe lacks a per-platform fake or changed without one, or the baseline is missing",
    EXIT_CONFIG: "bad [probe_fake_ratchet] table, baseline or arguments",
    EXIT_NOT_CONFIRMED: (
        "NOT CONFIRMED -- git or a file could not be read, so the probes were not fully checked"
    ),
}


def run(script: Path = SCRIPT) -> int:
    return run_ratchet(script, "probe fake ratchet", _PASS_LABEL, _FAIL_LABELS)


if __name__ == "__main__":
    sys.exit(run())
