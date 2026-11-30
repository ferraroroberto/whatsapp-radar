r"""The gate's personal-data stage: run the vendored script, map its exit code.

    & .\.venv\Scripts\python.exe -m scripts.personal_data_ratchet_gate

The vendored `scripts/personal_data_ratchet.py` is never edited here. This wrapper maps
its exits onto the gate: only 0 passes. Exit 3 (no term list for a term rule, git
unusable, or a file that cannot be read) means a rule was not measured, so it fails as
NOT CONFIRMED instead of reading as a pass or a skip. `verify-before-ship.ps1` calls the
wrapper, never the script; the shared mapping lives in `static_ratchet_gate`.

The script reports file, line and rule only, so echoing its output publishes no term.
A failure prints its reason on the last line and exits 1.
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

SCRIPT = REPO_ROOT / "scripts" / "personal_data_ratchet.py"

_PASS_LABEL = "no file carries more personal-data hits than its baseline"
_FAIL_LABELS = {
    EXIT_NEW: "a file gained a personal-data hit, or the baseline is missing",
    EXIT_CONFIG: "bad [personal_data_ratchet] table, term list, baseline or arguments",
    EXIT_NOT_CONFIRMED: "NOT CONFIRMED -- a rule is unknown (no term list) or a file is unreadable",
}


def run(script: Path = SCRIPT) -> int:
    return run_ratchet(script, "personal data ratchet", _PASS_LABEL, _FAIL_LABELS)


if __name__ == "__main__":
    sys.exit(run())
