r"""Run this app's Google consent, once, from the repository root.

    .\.venv\Scripts\python.exe -m scripts.google_consent

Run by the owner: it opens one Google consent page in a browser per grant, signed
in against the fleet's shared OAuth client, and saves each token where the
runtime reads it. Name one or more grants (``gmail``, ``calendar``,
``calendar-write``) to run only those. See ``docs/google-access.md``.
"""

from __future__ import annotations

import argparse
import logging
import sys

from src.config import load_config
from src.google_access import GRANT_IDS, google_connections
from src.google_oauth import ConsentError, GoogleLibrariesMissingError, SharedClientError, authorize

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Google consent for this app's grants.")
    parser.add_argument(
        "grants",
        nargs="*",
        metavar="grant",
        help=f"which grants to consent to: {', '.join(GRANT_IDS)} (default: all)",
    )
    args = parser.parse_args(argv)
    unknown = [grant for grant in args.grants if grant not in GRANT_IDS]
    if unknown:
        parser.error(f"unknown grant(s) {', '.join(unknown)}; choose from {', '.join(GRANT_IDS)}")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    wanted = args.grants or list(GRANT_IDS)
    for connection in google_connections(load_config()):
        if connection.id not in wanted:
            continue
        logger.info("ℹ️ Opening Google consent for %s", connection.label)
        try:
            authorize(connection.token_path, connection.scopes)
        except (ConsentError, GoogleLibrariesMissingError, SharedClientError) as exc:
            # Stop at the first refusal: the remaining grants stay as they were.
            logger.error("❌ %s: %s", connection.label, exc)
            return 1
        logger.info("✅ %s token saved", connection.label)
    return 0


if __name__ == "__main__":
    # A redirected stream is cp1252 on Windows, where the status glyphs do not encode.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    sys.exit(main())
