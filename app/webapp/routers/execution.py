"""Run queue (Activity's Run now): run the end-to-end
pipeline — or a single stage — and watch it live.

This router is a thin launcher over the CLI verbs. Every action maps to a
``python scripts/launcher.py <cmd>`` invocation spawned by :mod:`app.webapp.runs`, which
captures the process's combined output to ``output.log`` and parses its final
``__WR_RESULT__`` sentinel into a structured result. The router holds no business
logic: it validates the request, composes argv, and surfaces run records.

The pipeline is exposed both whole and in pieces so the operator can run the full
chain or validate one segment, live or dry:

* ``scan``      — the whole funnel (sync → Stage 1 → Stage 2 → digest → notify),
  live or ``dry_run`` (optionally windowed to the last ``days``).
* ``process``   — analyze monitored deltas on already-synced data (``review``),
  live or ``dry_run``.
* ``notify``    — (re)deliver a run's digest (the message stage).
* ``resync``    — incremental upsert from the connector buffer (no analysis).
* ``reprocess`` — guarded full cache rebuild (preserves operator state).

Only one run executes at a time (they share the SQLite store + connector buffer);
a second request returns 409.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.webapp import runs
from app.webapp.pools import HOT_POLL, run_in
from app.webapp.routers._helpers import db_path, get_conn, loads_json_column, maybe_json
from src.config import load_config
from src.connector.base import ConnectorStatus
from src.connector.factory import ConnectorBinding, build_connectors
from src.connector.gmail import GmailConnector
from src.db import store
from src.db.runs import FAMILY_KINDS, KIND_CALENDAR_SCAN
from src.family.scan_summary import normalize_scan_summary
from src.safe_files.safe_redact import redact
from src.web.demand_snapshot import DemandSnapshot

router = APIRouter()

# Actions whose argv carries a live/dry-run mode.
_MODAL_ACTIONS = {"scan", "process", *FAMILY_KINDS}
_VALID_MODES = {"live", "dry_run"}
_DAYS_MAX = 3650  # a generous ceiling; the UI offers small windows


def _compose_argv(action: str, body: dict[str, Any]) -> list[str]:
    """Translate a validated action + options into the launcher argv tail.

    Raises HTTPException(400/403) on bad input so nothing is ever spawned for a
    malformed request.
    """
    mode = str(body.get("mode") or "live")
    if action in _MODAL_ACTIONS and mode not in _VALID_MODES:
        raise HTTPException(status_code=400, detail=f"mode must be one of {sorted(_VALID_MODES)}")

    if action == "scan":
        argv = ["scan"]
        if mode == "dry_run":
            argv.append("--dry-run")
            days = body.get("days")
            if days is not None:
                ok = isinstance(days, int) and not isinstance(days, bool)
                if not ok or not 1 <= days <= _DAYS_MAX:
                    raise HTTPException(status_code=400, detail="days must be an int in 1..3650")
                argv += ["--days", str(days)]
        return argv

    if action == "process":
        argv = ["review"]
        if mode == "dry_run":
            argv.append("--dry-run")
        return argv

    if action == "notify":
        argv = ["notify"]
        run = body.get("run")
        if run is not None:
            if not isinstance(run, int) or isinstance(run, bool) or run < 1:
                raise HTTPException(status_code=400, detail="run must be a positive int")
            argv += ["--run", str(run)]
        return argv

    if action == "resync":
        return ["resync"]

    if action == "reprocess":
        # Destructive: the gate is enforced here too, not just in the UI, so a
        # direct API hit can't skip the acknowledgement.
        if not bool(body.get("confirm")):
            raise HTTPException(
                status_code=403,
                detail="reprocess rebuilds the cache and resets run history — confirm required",
            )
        return ["reprocess", "--confirm"]

    if action in FAMILY_KINDS:
        # Family checks: the same verb App Launcher Jobs schedule. A live
        # run honours the enable toggle and may send an alert; dry-run never does.
        argv = [action]
        if mode == "dry_run":
            argv.append("--dry-run")
        if action == KIND_CALENDAR_SCAN:
            # Every run this router spawns is a button press: Activity's Run-now
            # Calendar-sync step and the Family tab's Rehearse / Run sweep
            # controls. The webapp schedules nothing of its own, so an
            # explicit human request must never be eaten by `family.run_hour`'s
            # self-skip — a "Run sweep" at 22:00 has to sweep. The gate
            # governs the unattended App Launcher fire, which passes no --force.
            argv.append("--force")
        return argv

    raise HTTPException(status_code=400, detail=f"unknown action {action!r}")


def _calendar_source(cfg: Any, recent_runs: list[sqlite3.Row]) -> dict[str, Any]:
    """A read-only Calendar row for Sources health.

    Calendar is not a message connector — it feeds the family daily scan — so it
    is described from :class:`CalendarConfig` plus the last successful
    ``calendar-scan`` run in the unified store as its "last fetch".
    """
    calendar = cfg.calendar
    token_present = calendar.token_path.is_file()
    last_success = next(
        (
            row["started_at"]
            for row in recent_runs
            if row["kind"] == KIND_CALENDAR_SCAN and row["status"] == store.STATUS_COMPLETED
        ),
        None,
    )
    return {
        "source": "calendar",
        "name": "Google Calendar",
        "enabled": cfg.family.enabled,
        "configured": bool(calendar.accounts) and token_present,
        "authorized": token_present,
        "connected": token_present,
        "detail": "read-only Google Calendar",
        "token_present": token_present,
        "account_count": len(calendar.accounts),
        "accounts": [account.label or account.person for account in calendar.accounts],
        "last_success_at": last_success,
    }


@router.post("/api/execution/run")
async def start_execution_run(request: Request) -> dict[str, Any]:
    body = await maybe_json(request)
    action = str(body.get("action") or "").strip()
    if not action:
        raise HTTPException(status_code=400, detail="action is required")

    argv = _compose_argv(action, body)
    try:
        # Pin the child to the same DB the webapp reads (also keeps tests hermetic).
        started = runs.start_run(
            action, argv, env_overrides={"WR_DB_PATH": str(db_path(request))}
        )
    except runs.RunBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"spawn failed: {redact(exc)}") from exc
    return started


def _probe_source(binding: Any) -> tuple[Any, str | None]:
    """Connect one source, returning its status and (Gmail only) a masked account."""
    try:
        status = binding.connector.connect()
        account = None
        if isinstance(binding.connector, GmailConnector) and status.connected:
            profile = binding.connector.profile()
            account = profile.masked_email_address
    except Exception as exc:
        status = binding.connector.status()
        status = type(status)(
            status.name,
            False,
            f"status probe failed ({type(exc).__name__})",
        )
        account = None
    finally:
        binding.connector.stop()
    return status, account


#: Probe results the health route serves: ``(binding, status, masked account)``.
_Probed = list[tuple[ConnectorBinding, ConnectorStatus, str | None]]

# Source probes are network round trips (Gmail token refresh + profile), so
# they are refreshed in the background while the page is being read rather than
# on each request. Reads refresh every minute — the page's own cadence — for
# three minutes after the last read; anything older than five minutes is
# rebuilt inline and never served as current.
_PROBE_REFRESH_S = 60.0
_PROBE_DEMAND_S = 180.0
_PROBE_STALE_S = 300.0
_probe_init_lock = threading.Lock()


def _token_grant(token: Path) -> str:
    """A digest of the OAuth grant the token file holds, or ``""`` when there is none.

    It covers the refresh token and client, not the file's mtime: every probe
    rewrites the file when the hour-long access token expires, and keying on
    that rewrite made the next read rebuild inline, network round trips and all.
    Re-authorizing issues a new refresh token, so it still changes the digest.
    """
    try:
        data = json.loads(token.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    grant = f"{data.get('client_id', '')}\n{data.get('refresh_token', '')}"
    return hashlib.sha256(grant.encode("utf-8")).hexdigest()


def _probe_key() -> str:
    """Fingerprint of everything a probe result depends on.

    A settings edit (sources, whitelist, connector, token) or a re-authorized
    token changes it, so the next read rebuilds instead of serving the old state.
    """
    cfg = load_config()
    grant = _token_grant(cfg.gmail.token_path)
    return repr((cfg.sources, cfg.connector, cfg.linked_device_dir, cfg.gmail, grant))


def _probe_all() -> _Probed:
    return [(binding, *_probe_source(binding)) for binding in build_connectors(load_config())]


def _source_probe(request: Request) -> DemandSnapshot[_Probed]:
    with _probe_init_lock:
        snapshot: DemandSnapshot[_Probed] | None = getattr(request.app.state, "source_probe", None)
        if snapshot is None:
            snapshot = DemandSnapshot(
                _probe_all,
                _probe_key,
                refresh_s=_PROBE_REFRESH_S,
                demand_s=_PROBE_DEMAND_S,
                stale_s=_PROBE_STALE_S,
                name="source-probe",
            )
            request.app.state.source_probe = snapshot
        return snapshot


def _gmail_health_extras(cfg: Any, status: Any, account: str | None) -> dict[str, Any]:
    whitelist = {
        "senders": [
            {"address": sender.address, "name": sender.name}
            for sender in cfg.gmail.senders
        ],
        "labels": [
            {"name": label.name, "display_name": label.display_name}
            for label in cfg.gmail.labels
        ],
    }
    return {
        "read_only": True,
        "account": account,
        "token_present": cfg.gmail.token_path.is_file(),
        "whitelist": whitelist,
        "whitelist_valid": status.connected,
        "history_scope": "All messages matching the whitelist; no lookback limit.",
    }


@router.get("/api/execution/health")
def execution_health(request: Request) -> dict[str, Any]:
    """Truthful, secret-free status for every configured message source.

    A plain ``def`` on purpose: the connector probes are blocking network
    I/O (Gmail token refresh + profile calls), and Starlette runs a sync route in
    its threadpool, so a slow upstream can't freeze the event loop — and with it
    ``/healthz`` and every other request. The probes come from the demand-driven
    snapshot (``probed_age_s`` says how old); the stored counts and sync history
    are read fresh from the database on every call.
    """
    cfg = load_config()
    conn = store.connect(db_path(request))
    try:
        aggregates = {row["source"]: dict(row) for row in store.source_overview(conn)}
        syncs = [dict(row) for row in store.recent_syncs(conn, 100)]
        statuses = []
        probed, probed_age_s = _source_probe(request).get()
        for binding, status, account in probed:
            source_syncs = [row for row in syncs if row["connector_source"] == binding.source]
            last_attempt = source_syncs[0] if source_syncs else None
            last_success = next(
                (row for row in source_syncs if row["status"] == "success"), None
            )
            stored = aggregates.get(binding.source, {})
            item: dict[str, Any] = {
                "source": binding.source,
                "name": status.name,
                "enabled": binding.source in cfg.sources,
                "configured": (
                    bool(cfg.gmail.senders or cfg.gmail.labels)
                    and cfg.gmail.token_path.is_file()
                    if binding.source == "gmail"
                    else True
                ),
                "authorized": status.connected,
                "connected": status.connected,
                "detail": status.detail,
                "stored_channels": int(stored.get("channels") or 0),
                "stored_messages": int(stored.get("messages") or 0),
                "monitored_channels": int(stored.get("monitored") or 0),
                "latest_stored_at": stored.get("latest_message_at"),
                "last_attempt": last_attempt,
                "last_success": last_success,
            }
            if binding.source == "gmail":
                item.update(_gmail_health_extras(cfg, status, account))
            statuses.append(item)
        # Overall health reflects the *message* sources only; the calendar row is
        # a read-only, non-ingesting source appended for visibility.
        connected = bool(statuses) and all(item["connected"] for item in statuses)
        detail = "; ".join(
            f"{item['source']}: {item['detail']}" for item in statuses
        )
        calendar_runs = store.list_runs_by_kind(conn, (KIND_CALENDAR_SCAN,))
        sources = [*statuses, _calendar_source(cfg, calendar_runs)]
        return {
            "name": statuses[0]["name"] if len(statuses) == 1 else "multi-source",
            "connected": connected,
            "detail": detail,
            "sources": sources,
            "probed_age_s": round(probed_age_s, 1),
        }
    except ValueError as exc:
        return {
            "name": "multi-source",
            "connected": False,
            "detail": str(exc),
            "sources": [],
            "probed_age_s": 0.0,
        }
    finally:
        conn.close()


@router.get("/api/execution/syncs")
async def list_syncs(
    limit: int = 20,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Recent sync deltas + current stored totals (the 'is it working?' view).

    Every sync path writes a ``sync_log`` row, so this lists when each ran and how
    many chats/messages it added — covering scheduled Jobs the run viewer can't
    see. ``totals`` are the live counts so the operator can confirm the store is
    actually growing.
    """
    limit = max(1, min(limit, 100))
    rows = [dict(r) for r in store.recent_syncs(conn, limit)]
    by_source = {
        row["source"]: {
            "channels": int(row["channels"]),
            "monitored": int(row["monitored"]),
            "messages": int(row["messages"]),
            "latest_message_at": row["latest_message_at"],
        }
        for row in store.source_overview(conn)
    }
    totals = {
        "chats": store.count_chats(conn),
        "messages": store.message_count_total(conn),
        "by_source": by_source,
    }
    return {"syncs": rows, "totals": totals}


def _fs_mode(record: dict[str, Any]) -> str:
    argv = record.get("argv") or []
    return "dry_run" if "--dry-run" in argv else "live"


def _db_run_record(row: sqlite3.Row) -> dict[str, Any]:
    """Shape a DB run row as a run record for the unified runs list/viewer.

    Covers runs launched outside the webapp (CLI, App Launcher Jobs) which have
    no filesystem record: family checks carry their summary payload as the
    result; scan/process rows rebuild the funnel from the DB columns.
    """
    rid = int(row["id"])
    kind = row["kind"]
    if kind in FAMILY_KINDS:
        result = normalize_scan_summary(loads_json_column(row["summary_json"]))
    else:
        result = {
            "kind": kind,
            "run_id": rid,
            "funnel": {
                "messages_synced": int(row["messages_synced"]),
                "chats_monitored": int(row["chats_monitored"]),
                "chats_with_delta": int(row["chats_reviewed"]),
                "transcriptions": int(row["transcriptions"]),
                "stage1_passed": int(row["stage1_passed"]),
                "stage2_llm_calls": int(row["stage2_llm_calls"]),
                "actionable": int(row["actionable"]),
            },
            "notification_status": row["notification_status"],
            "sources": loads_json_column(row["source_funnel_json"]) or {},
        }
    return {
        "kind": kind,
        "run_id": f"db-{rid}",
        "db_run_id": rid,
        "origin": "db",
        "status": row["status"],
        "mode": row["mode"],
        "started_at": row["started_at"],
        "finished_at": row["completed_at"],
        "error": row["error"],
        "result": result,
        "output_tail": "(launched outside the webapp — no captured output; "
        "the run record above is the full outcome)",
    }


#: Self-skips are almost all of a full-rate ``traffic-check`` kind's newest
#: records, and of a generously-armed ``calendar-scan``'s
#: — reading only the caller's requested `limit`
#: from :func:`app.webapp.runs.list_runs` before filtering them out could
#: starve the result of real runs entirely. Widen the read to the retention
#: cap (:data:`app.webapp.runs.RETENTION_PER_KIND`) when filtering, which is
#: still bounded — it can never scan more than what retention guarantees is on
#: disk for that kind.
_SKIP_FILTER_READ_LIMIT = runs.RETENTION_PER_KIND


@router.get("/api/execution/runs")
async def list_execution_runs(
    request: Request,
    limit: int = 50,
    include_skipped: bool = False,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Unified recent runs: one entry per execution across both stores.

    Filesystem records (webapp-launched, carry live output) are merged with DB
    run rows (every launch) by the DB run id; DB-only rows — scheduled scans and
    family checks — synthesize a record so nothing that ran is invisible here.

    Self-skips (``result.status == "skipped"``) are excluded from the default
    response — at full fire rate ``traffic-check``'s cadence skips are
    ~11 of every 12 of that kind's records, and ``calendar-scan``'s
    ``family.run_hour`` skips scale the same way with how generously the
    App Launcher job is armed. Both would otherwise drown the real runs in
    "Recent runs". They are never deleted — retention is the separate,
    unrelated cap in :func:`app.webapp.runs.prune_runs` — and stay fetchable
    with ``include_skipped=true``; ``skipped_count`` reports how many were
    hidden so the count itself stays visible even when the rows don't.
    ``skipped_by_kind`` splits that total per run kind, so the Activity
    tab can show a scope only its own kind's skips.
    """
    limit = max(1, min(limit, 200))
    read_limit = limit if include_skipped else max(limit, _SKIP_FILTER_READ_LIMIT)
    merged: list[dict[str, Any]] = []
    by_db_id: dict[int, dict[str, Any]] = {}
    skipped_count = 0
    skipped_by_kind: dict[str, int] = {}
    # Off the event loop on its own pool: it stats the runs folder, and the poll lands every 1.5 s.
    for record in await run_in(HOT_POLL, runs.list_runs, read_limit):
        record.setdefault("mode", _fs_mode(record))
        result = record.get("result")
        is_skip = isinstance(result, dict) and result.get("status") == "skipped"
        if is_skip:
            skipped_count += 1
            kind = str(record.get("kind") or "")
            skipped_by_kind[kind] = skipped_by_kind.get(kind, 0) + 1
            if not include_skipped:
                continue
        db_id = record.get("db_run_id")
        if not isinstance(db_id, int):
            db_id = result.get("run_id") if isinstance(result, dict) else None
        if isinstance(db_id, int):
            record["db_run_id"] = db_id
            by_db_id[db_id] = record
        merged.append(record)
    for row in store.list_review_runs(conn, limit):
        rid = int(row["id"])
        matched = by_db_id.get(rid)
        if matched is not None:
            # The DB row is authoritative for timing (one clock, UTC) and — for
            # scan runs — the live/dry mode; process rows keep the argv-derived
            # mode ('review' in the DB conflates the two).
            matched["started_at"] = row["started_at"]
            if row["mode"] in ("live", "dry_run"):
                matched["mode"] = row["mode"]
            continue
        merged.append(_db_run_record(row))
    merged.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return {
        "active": runs.active_run(),
        "runs": merged[:limit],
        "skipped_count": skipped_count,
        "skipped_by_kind": skipped_by_kind,
    }


@router.get("/api/execution/runs/{kind}/{run_id}")
async def get_execution_run(
    request: Request,
    kind: str,
    run_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if run_id.startswith("db-"):
        try:
            rid = int(run_id[3:])
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="run not found") from exc
        row = store.review_run(conn, rid)
        if row is None or row["kind"] != kind:
            raise HTTPException(status_code=404, detail="run not found")
        # A run launched from the webapp or the CLI left a record with its
        # captured output: serve that, with the DB row's timing and mode.
        captured = runs.find_by_db_run_id(kind, rid)
        if captured is None:
            return {"run": _db_run_record(row)}
        captured["started_at"] = row["started_at"]
        if row["mode"] in ("live", "dry_run"):
            captured["mode"] = row["mode"]
        else:
            captured.setdefault("mode", _fs_mode(captured))
        return {"run": captured}
    record = runs.get_run(kind, run_id)
    if record is None:
        raise HTTPException(status_code=404, detail="run not found")
    record.setdefault("mode", _fs_mode(record))
    return {"run": record}


@router.post("/api/execution/runs/{kind}/{run_id}/kill")
async def kill_execution_run(request: Request, kind: str, run_id: str) -> dict[str, Any]:
    if runs.get_run(kind, run_id, with_output=False) is None:
        raise HTTPException(status_code=404, detail="run not found")
    signalled = runs.kill_run(kind, run_id)
    if not signalled:
        raise HTTPException(status_code=409, detail="run is not the active, running run")
    return {"kind": kind, "run_id": run_id, "signalled": True}
