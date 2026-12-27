"""Disposable webapp boot for the clean-tree ratchet (``[clean_tree_ratchet]`` in ``.fleet.toml``).

The ratchet runs this, waits for ``/healthz`` and stops it, then compares ``git status``.
The environment is the e2e autoboot's (``tests.e2e.conftest.disposable_env``): a seeded
scratch database, the fixture connector, the stub classifier and no notifier. On top of
it the logs and run records move into the scratch folder, the start-up update check (which
fetches and can pull the checkout) is off, and the ES-module bundle is off because a cold
build downloads esbuild.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.e2e.conftest import disposable_env  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Boot a disposable webapp on a given port.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()

    os.environ.update(disposable_env(args.data_dir))
    os.environ["WR_LOG_DIR"] = str(args.data_dir / "logs")
    os.environ["WR_STARTUP_UPDATE"] = "off"
    os.environ["WR_JS_BUNDLE"] = "off"

    # Imported after the environment is set: the server module builds the app on import.
    from app.webapp import runs, serve

    # Start-up prunes old run records, and their folder has no environment override.
    runs.RUNS_DIR = args.data_dir / "runs"
    return serve.main(["--host", "127.0.0.1", "--port", str(args.port), "--log-level", "warning"])


if __name__ == "__main__":
    sys.exit(main())
