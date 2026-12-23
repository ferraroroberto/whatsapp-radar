"""Run-record + output-streaming infra for the run queue and Activity's run sheet.

Mirrors App Launcher's job-run model (``src/jobs.py`` there): each Execution
action runs as a detached subprocess whose combined stdout+stderr streams to
``output.log``, beside a ``run.json`` holding lifecycle metadata plus the parsed
structured result. The webapp polls the run directory — a finished run is a
static log, a running one keeps growing — so the phone sees the process byte by
byte exactly as it would in App Launcher's Jobs tab.

Why a subprocess and not an in-process call: Run now is where the
operator *validates* the very command App Launcher Jobs will schedule
(``python scripts/launcher.py scan|resync|reprocess``). Running the identical process
here means what you watch is byte-for-byte what runs there. The structured
outcome (funnel / counts) rides back on the ``__WR_RESULT__`` sentinel line the
CLI prints last (see :mod:`src.runs.runresult`).

Single-flight: only one run at a time, because every action shares the one
SQLite store and connector buffer. A second request while one is in flight is
rejected (the router turns :class:`RunBusyError` into HTTP 409).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from src.db.runs import STATUS_COMPLETED, STATUS_FAILED, STATUS_RUNNING
from src.files.atomic_write import atomic_write_text
from src.files.paths import PROJECT_ROOT
from src.files.runtime_files import make_dirs, open_for_write
from src.no_window import NEW_GROUP_NO_WINDOW
from src.runs.runresult import parse_result, strip_result_line

logger = logging.getLogger(__name__)

RUNS_DIR = PROJECT_ROOT / "webapp" / "runs"
_LAUNCHER = PROJECT_ROOT / "scripts" / "launcher.py"

#: Retention cap: each kind directory keeps at most this many run
#: records, newest first. A hard count bound, not an age cap — it directly
#: guarantees "cannot grow without bound" regardless of fire rate.
RETENTION_PER_KIND = 200

#: Seconds the prune that follows every finished run may spend deleting. It sits
#: on the exit path of every scheduled Job, and on a slow filesystem one
#: ``rmtree`` has taken ~20 s, so an unbounded sweep held a 1-second run open
#: for minutes. What is left over is caught by the next run's pass.
POST_RUN_PRUNE_BUDGET_S = 10.0

#: A pass slower than this is logged with its duration, so a slow filesystem
#: shows up in the log before it costs a Job its timeout.
_SLOW_PRUNE_S = 2.0

#: A "running" record older than this is presumed dead, not in-flight.
#: Only a CLI/Jobs-launched run can be stuck here — the webapp's own runs are
#: always tracked by :func:`active_run` and excluded from pruning directly.
#: Without this escape a crashed CLI run (killed before it could finalize its
#: record) would stay "running" forever and be immortal against every future
#: prune pass.
_STALE_RUNNING_HOURS = 24

#: Set on a child this module captures, so a CLI that would otherwise open its
#: own run record (:mod:`app.cli.runlog`) knows to stand down — one
#: process must never be captured twice.
CAPTURED_ENV_VAR = "WR_RUN_CAPTURED"
# Cap the tail we scan for the result sentinel + return to the UI. Generous —
# a scan's per-chat progress for a realistic monitored set stays well under it.
_TAIL_BYTES = 256 * 1024

# Single-flight guard. The webapp is one process, so an in-memory handle to the
# one active run is enough; on restart an interrupted run is simply orphaned
# (its on-disk status stays "running" until re-derived — acceptable, matching
# App Launcher's stuck-run handling).
_LOCK = threading.Lock()
_ACTIVE: dict[str, Any] | None = None


class RunBusyError(Exception):
    """Raised when a run is requested while another is still in flight."""


def now_iso() -> str:
    """The one clock every run record is stamped with.

    UTC with an explicit offset — the same discipline as the DB store, so the
    same run can never show two different times across surfaces. Public
    because the CLI writes records of its own (:mod:`app.cli.runlog`) and
    must share this clock rather than pick a second one.
    """
    return datetime.now(UTC).isoformat(timespec="seconds")


def _python() -> str:
    """The interpreter to launch the CLI with — this repo's venv, else current."""
    candidate = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    return str(candidate) if candidate.is_file() else sys.executable


# ----------------------------------------------------------- run records


def new_run_id() -> str:
    """A sortable, filesystem-safe run id (second resolution)."""
    return datetime.now().strftime("%Y%m%dT%H%M%S")


def new_run_dir(kind: str, run_id: str) -> Path:
    """Create ``webapp/runs/<kind>/<run_id>/``, disambiguating same-second ids.

    ``mkdir`` *is* the claim: a check-then-create would race, and two
    processes really can land in the same second (a scheduled App Launcher Job
    firing while the operator launches from the webapp).
    """
    base = RUNS_DIR / kind
    make_dirs(base)
    target = base / run_id
    n = 2
    while True:
        try:
            make_dirs(target, parents=False, exist_ok=False)
            return target
        except FileExistsError:
            target = base / f"{run_id}-{n}"
            n += 1


def write_run_json(run_dir: Path, **fields: Any) -> None:
    """Atomic, merging write of ``run_dir/run.json`` (skips ``None`` values)."""
    target = run_dir / "run.json"
    existing: dict[str, Any] = {}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
    existing.update({k: v for k, v in fields.items() if v is not None})
    atomic_write_text(target, json.dumps(existing, indent=2))


def read_run(run_dir: Path) -> dict[str, Any]:
    """Read ``run.json``; missing/corrupt → empty dict."""
    target = run_dir / "run.json"
    if not target.exists():
        return {}
    try:
        data: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
        return data
    except (OSError, json.JSONDecodeError):
        return {}


def read_output_tail(run_dir: Path, max_bytes: int = _TAIL_BYTES) -> str:
    """Up to the last ``max_bytes`` of ``output.log`` (decoded lossily)."""
    target = run_dir / "output.log"
    if not target.is_file():
        return ""
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # drop a partial first line after the seek
            data = fh.read()
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _run_dir_for(kind: str, run_id: str) -> Path | None:
    candidate = RUNS_DIR / kind / run_id
    return candidate if candidate.is_dir() else None


def get_run(kind: str, run_id: str, *, with_output: bool = True) -> dict[str, Any] | None:
    """One run's record (run.json) plus its live output tail, or None if absent.

    ``output_tail`` is filtered for display: the result sentinel line the
    webapp itself parses (:func:`~src.runs.runresult.parse_result`) carries the
    whole result payload verbatim — calendar ids and street addresses for a
    family check — and this is the only surface that echoed it raw into the
    DOM. Stripped here, not in :func:`read_output_tail`, which
    :func:`finalize_record` still reads unfiltered to recover the result.
    """
    run_dir = _run_dir_for(kind, run_id)
    if run_dir is None:
        return None
    record = read_run(run_dir)
    record.setdefault("kind", kind)
    record.setdefault("run_id", run_id)
    if with_output:
        record["output_tail"] = strip_result_line(read_output_tail(run_dir))
    return record


def find_by_db_run_id(kind: str, db_run_id: int) -> dict[str, Any] | None:
    """The record of ``kind`` that finalized with ``db_run_id``, with its output.

    The Activity run sheet opens runs by their DB id; this finds the
    captured output a webapp- or CLI-launched run left behind. Scans the kind's
    newest :data:`RETENTION_PER_KIND` records at most, which is everything
    retention keeps; None when no record carries that id.
    """
    kind_dir = RUNS_DIR / kind
    if not kind_dir.is_dir():
        return None
    names = sorted((e.name for e in kind_dir.iterdir() if e.is_dir()), reverse=True)
    for name in names[:RETENTION_PER_KIND]:
        if read_run(kind_dir / name).get("db_run_id") == db_run_id:
            return get_run(kind, name)
    return None


#: What identifies one version of a ``run.json``: the writer replaces it
#: atomically, so a rewrite changes the file id even when size and mtime tie.
_FileSig = tuple[int, int, int]


class _KindListing:
    """One kind directory's sorted names and the records read from them."""

    __slots__ = ("dir_mtime_ns", "names", "records")

    def __init__(self, dir_mtime_ns: int, names: list[str]) -> None:
        self.dir_mtime_ns = dir_mtime_ns
        self.names = names
        self.records: dict[str, tuple[_FileSig | None, dict[str, Any]]] = {}


# The listing cache. The Activity poll lists runs every 1.5 s while a run is in
# flight, and a re-read of every ``run.json`` per poll is the cost it removes:
# an unchanged folder is answered from here with stat calls only. The lock
# covers the dicts because the router calls in from a worker thread.
_LISTING_LOCK = threading.Lock()
_LISTINGS: dict[Path, _KindListing] = {}


def _run_json_sig(run_dir: Path) -> _FileSig | None:
    """The version of ``run_dir/run.json``, or None when it is absent."""
    try:
        st = os.stat(run_dir / "run.json")
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _kind_listing(kind_dir: Path) -> _KindListing | None:
    """The cached listing of ``kind_dir``, rescanned only when its mtime moved.

    ``os.stat`` rather than ``DirEntry.stat``: on Windows the latter reports the
    directory index's copy of the timestamp, which can lag a just-made run
    directory, and a stale answer here would hide a new run.
    """
    try:
        mtime_ns = os.stat(kind_dir).st_mtime_ns
    except OSError:
        _LISTINGS.pop(kind_dir, None)
        return None
    cached = _LISTINGS.get(kind_dir)
    if cached is not None and cached.dir_mtime_ns == mtime_ns:
        return cached
    names = sorted((e.name for e in os.scandir(kind_dir) if e.is_dir()), reverse=True)
    fresh = _KindListing(mtime_ns, names)
    if cached is not None:
        # Keep the records of names that survived the rescan, drop the rest: the
        # cache stays bounded by what is on disk.
        keep = set(names)
        fresh.records = {n: rec for n, rec in cached.records.items() if n in keep}
    _LISTINGS[kind_dir] = fresh
    return fresh


def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    """Newest-first run records across all kinds (no output bytes — cheap).

    Bounded per kind: run-id directory names are timestamp-sortable, so the
    newest ``limit`` names of each kind are the only candidates that can survive
    the final cross-kind truncation — reading the rest would be wasted I/O.

    This matters because the CLI writes a record too, and the
    volume is real: App Launcher fires ``traffic-check`` every 5 minutes against
    a 30-minute in-process cadence, so ~288 records a day land here (~240 of them
    self-skips) and this function runs on every Execution-tab poll. Deliberately
    a read bound and not a cleanup — this function never deletes a run; the
    retention cap lives in :func:`prune_runs`.

    Cached by file stat: a kind directory is rescanned only when its mtime
    moves, and a ``run.json`` is re-read only when its version
    (:data:`_FileSig`) differs from the one cached, so an unchanged folder costs
    stat calls and no reads. Blocking filesystem work: async callers run it in a
    worker thread. Each record is a fresh top-level dict, so a caller may add or
    replace keys; the values under them are shared and read-only.
    """
    if not RUNS_DIR.is_dir():
        return []
    rows: list[tuple[str, dict[str, Any]]] = []
    with _LISTING_LOCK:
        for kind_dir in sorted(RUNS_DIR.iterdir()):
            if not kind_dir.is_dir():
                continue
            listing = _kind_listing(kind_dir)
            if listing is None:
                continue
            for name in listing.names[:limit]:
                sig = _run_json_sig(kind_dir / name)
                cached = listing.records.get(name)
                if cached is not None and cached[0] == sig:
                    base = cached[1]
                else:
                    base = read_run(kind_dir / name)
                    listing.records[name] = (sig, base)
                record = dict(base)
                record.setdefault("kind", kind_dir.name)
                record.setdefault("run_id", name)
                # Sort key: the run id is timestamp-sortable within a kind; pair it
                # with started_at so cross-kind ordering is by wall-clock start.
                rows.append((str(record.get("started_at") or name), record))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [record for _, record in rows[:limit]]


def _is_stale_running(run_dir: Path, record: dict[str, Any]) -> bool:
    """True if a still-"running" record is older than :data:`_STALE_RUNNING_HOURS`.

    Prefers the recorded ``started_at`` (always stamped by :func:`now_iso` at
    creation); falls back to the run directory's own mtime if that's missing
    or unparseable, so a corrupt/partial ``run.json`` still ages out.
    """
    started_dt: datetime | None = None
    started_at = record.get("started_at")
    if isinstance(started_at, str):
        try:
            started_dt = datetime.fromisoformat(started_at)
        except ValueError:
            started_dt = None
    if started_dt is None:
        try:
            started_dt = datetime.fromtimestamp(run_dir.stat().st_mtime, tz=UTC)
        except OSError:
            return False
    if started_dt.tzinfo is None:
        started_dt = started_dt.replace(tzinfo=UTC)
    age_hours = (datetime.now(UTC) - started_dt).total_seconds() / 3600
    return age_hours >= _STALE_RUNNING_HOURS


def prune_runs(budget_s: float | None = None) -> None:
    """Cap each kind directory at the newest :data:`RETENTION_PER_KIND` records.

    Called after every run finishes (webapp- and CLI-launched alike, with
    :data:`POST_RUN_PRUNE_BUDGET_S`) and once at webapp startup to sweep any
    backlog (unbounded). Names are timestamp-sortable, so this is a name sort,
    not a ``stat()`` scan.

    Never deletes: the webapp's own in-flight run (:func:`active_run`), or a
    still-"running" record younger than :data:`_STALE_RUNNING_HOURS` (a
    genuinely in-flight CLI/Jobs run that has no webapp handle to check against).
    An older "running" record has no live watcher left to finalize it — the
    process behind it crashed or was killed — so it is treated as dead and
    pruned like any other name past the cap.

    Tolerant of a locked directory (an open ``output.log`` handle on Windows
    cannot be unlinked): that directory is skipped this pass and retried next
    time, logged rather than raised. With ``budget_s`` set, deletion stops once
    that many seconds have passed and the remainder waits for the next pass.
    """
    if not RUNS_DIR.is_dir():
        return
    started = time.monotonic()
    active = active_run()
    deferred = 0
    for kind_dir in sorted(RUNS_DIR.iterdir()):
        if not kind_dir.is_dir():
            continue
        names = sorted(
            (entry.name for entry in kind_dir.iterdir() if entry.is_dir()), reverse=True
        )
        stale_names = names[RETENTION_PER_KIND:]
        if not stale_names:
            continue
        pruned = 0
        locked = 0
        for name in stale_names:
            if budget_s is not None and time.monotonic() - started > budget_s:
                deferred += 1
                continue
            if active is not None and active["kind"] == kind_dir.name and active["run_id"] == name:
                continue
            run_dir = kind_dir / name
            record = read_run(run_dir)
            if record.get("status") == STATUS_RUNNING and not _is_stale_running(run_dir, record):
                continue
            try:
                shutil.rmtree(run_dir)
                pruned += 1
            except OSError as exc:
                locked += 1
                logger.warning(f"⚠️ could not prune run {kind_dir.name}/{name} (locked?): {exc}")
        if pruned:
            logger.info(
                f"🧹 pruned {pruned} run(s) for kind {kind_dir.name} "
                f"(kept newest {RETENTION_PER_KIND})"
            )
        if locked:
            logger.info(f"⏭ left {locked} locked run(s) for kind {kind_dir.name}; will retry")
    elapsed = time.monotonic() - started
    if deferred:
        logger.info(
            f"⏸ prune stopped at its {budget_s:.0f}s budget after {elapsed:.1f}s; "
            f"{deferred} run(s) past the cap left for the next pass"
        )
    elif elapsed > _SLOW_PRUNE_S:
        logger.info(f"🐢 prune pass took {elapsed:.1f}s (slow filesystem?)")


# ----------------------------------------------------------- spawn / watch


def active_run() -> dict[str, Any] | None:
    """The in-flight run's ``{kind, run_id}``, or None if idle."""
    with _LOCK:
        if _ACTIVE is not None and _ACTIVE["proc"].poll() is None:
            return {"kind": _ACTIVE["kind"], "run_id": _ACTIVE["run_id"]}
    return None


def start_run(
    kind: str, argv_tail: list[str], *, env_overrides: dict[str, str] | None = None
) -> dict[str, Any]:
    """Spawn ``launcher.py <argv_tail>`` detached, capturing output. Single-flight.

    Returns ``{kind, run_id}``. Raises :class:`RunBusyError` if a run is already
    in flight. ``env_overrides`` (e.g. ``WR_DB_PATH``) is layered onto the child
    env so the spawned CLI targets exactly the DB the webapp is reading.
    """
    global _ACTIVE
    with _LOCK:
        if _ACTIVE is not None and _ACTIVE["proc"].poll() is None:
            raise RunBusyError(
                f"a {_ACTIVE['kind']} run ({_ACTIVE['run_id']}) is still in progress"
            )

        run_id = new_run_id()
        run_dir = new_run_dir(kind, run_id)
        rid = run_dir.name
        write_run_json(
            run_dir,
            kind=kind,
            run_id=rid,
            status=STATUS_RUNNING,
            started_at=now_iso(),
            argv=argv_tail,
            origin="webapp",
        )

        # CAPTURED_ENV_VAR tells the child's own capture layer to stand down:
        # this run's output is already being written to output.log below, and a
        # second record for the same process would double-list it.
        env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            CAPTURED_ENV_VAR: "1",
        }
        if env_overrides:
            env.update(env_overrides)

        log_fh: IO[bytes] = open_for_write(run_dir / "output.log", "wb")
        try:
            proc = subprocess.Popen(
                [_python(), str(_LAUNCHER), *argv_tail],
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=NEW_GROUP_NO_WINDOW,
                close_fds=True,
            )
        except OSError as exc:
            log_fh.close()
            write_run_json(
                run_dir, status=STATUS_FAILED, finished_at=now_iso(), error=f"spawn failed: {exc}"
            )
            raise

        write_run_json(run_dir, pid=proc.pid)
        _ACTIVE = {"kind": kind, "run_id": rid, "dir": run_dir, "proc": proc}
        threading.Thread(
            target=_watch, args=(rid, run_dir, proc, log_fh), daemon=True
        ).start()
        return {"kind": kind, "run_id": rid}


def finalize_record(run_dir: Path, exit_code: int | None) -> None:
    """Write a finished run's terminal ``run.json`` fields.

    The one definition of what "finished" looks like on disk, shared by the
    webapp's watcher thread and the CLI's own capture (:mod:`app.cli.runlog`)
    — two writers of the same record must not drift in shape.

    ``exit_code`` is ``None`` when the process died without yielding one (an
    exception escaping the CLI); that is a failure, and the field is simply
    omitted rather than guessed at.

    Also prunes — every finished run is exactly the moment volume grows,
    so this is the one place both writers' post-run pruning needs to happen.
    """
    result = parse_result(read_output_tail(run_dir))
    fields: dict[str, Any] = {
        "status": STATUS_COMPLETED if exit_code == 0 else STATUS_FAILED,
        "exit_code": exit_code,
        "finished_at": now_iso(),
    }
    if result is not None:
        fields["result"] = result
        # The CLI's DB run id, when the verb records one — the merge key that
        # lets the runs list show one entry per execution across stores.
        if isinstance(result.get("run_id"), int):
            fields["db_run_id"] = result["run_id"]
    write_run_json(run_dir, **fields)
    prune_runs(budget_s=POST_RUN_PRUNE_BUDGET_S)


def _watch(run_id: str, run_dir: Path, proc: subprocess.Popen[bytes], log_fh: IO[bytes]) -> None:
    """Wait for the run to exit, then finalize run.json + extract the result."""
    global _ACTIVE
    try:
        exit_code = proc.wait()
    finally:
        log_fh.close()
    finalize_record(run_dir, exit_code)
    with _LOCK:
        if _ACTIVE is not None and _ACTIVE["run_id"] == run_id:
            _ACTIVE = None


def kill_run(kind: str, run_id: str) -> bool:
    """Terminate the run if it is the active, still-running one. True if signalled.

    The CLI does its work in-process (no grandchildren), so terminating the
    launched interpreter is sufficient — no process-tree walk needed.
    """
    with _LOCK:
        active = _ACTIVE
        if (
            active is not None
            and active["kind"] == kind
            and active["run_id"] == run_id
            and active["proc"].poll() is None
        ):
            active["proc"].terminate()
            return True
    return False
