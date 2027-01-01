"""Hard time limit on reading one source into the store.

A read that starves (a saturated CPU, a swapping box) would otherwise run until
the Job's own watchdog kills the process, which leaves no reason in the log. A
timer thread ends it first with a named reason and :data:`EXIT_READ_TIMEOUT`,
also when the reading code is blocked and could not check a deadline itself. The
run row it leaves ``running`` is closed by ``store.reconcile_stale_runs``.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from src.runs.progress import Progress, emit

logger = logging.getLogger(__name__)

#: Process exit code of a reading stall (``EX_TEMPFAIL``: try again later).
EXIT_READ_TIMEOUT = 75


@contextmanager
def read_deadline(seconds: float, source: str, progress: Progress | None = None) -> Iterator[None]:
    """End the process if the block runs longer than ``seconds``; ``<= 0`` is off.

    Only for command-line runs: expiry exits the whole process.
    """
    if seconds <= 0:
        yield
        return

    def expire() -> None:
        reason = f"reading timed out after {seconds:.0f} s ({source})"
        try:
            logger.error("❌ %s — exit %d", reason, EXIT_READ_TIMEOUT)
            emit(progress, f"✗ {reason}")
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(EXIT_READ_TIMEOUT)

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
