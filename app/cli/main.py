"""Command-line entry point.

Commands: status | ingest | chats | monitor | ignore | review | scan | notify |
resync | reprocess | gmail-survey. The CLI wires the boundaries together but holds no business
logic of its own.

``scan``, ``resync`` and ``reprocess`` are the launchable Execution-tab pieces:
each streams human-readable progress to stdout and prints one final structured
``__WR_RESULT__`` sentinel line the webapp parses for the funnel/counts. They run
identically whether fired here, from App Launcher Jobs, or spawned by the webapp.

A launchable verb fired *here* also writes its own filesystem run
record — see :mod:`app.cli.runlog` — so the Execution tab shows a scheduled
run's output, not merely its outcome.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime

from app.cli import runlog, stack_watchdog
from src.analysis.classify.classifier import build_stage2_classifier
from src.analysis.gmail_survey import run_gmail_survey
from src.analysis.scanning.pipeline import Mode, scan, scan_outcome_to_dict
from src.config import Config, load_config
from src.connector.factory import ConnectorBinding, build_connectors
from src.connector.preflight import ConnectorOffline, preflight
from src.db import store
from src.db.delivery_status import (
    DELIVERY_FAILED,
    DELIVERY_NONE,
    DELIVERY_SKIPPED,
    run_delivery_ok,
)
from src.db.reprocess import reprocess, reprocess_outcome_to_dict
from src.db.runs import FAMILY_KINDS, KIND_CALENDAR_SCAN, KIND_TRAFFIC_CHECK
from src.db.sync import resync, resync_outcome_to_dict, sync_sources
from src.delivery import deliver_digest
from src.delivery.alert import send_alert
from src.family import calendar_scan, traffic_check
from src.family.leg_status import count_legs
from src.family.travel_blocks_report import format_travel_blocks_progress
from src.logging_setup import configure_file_logging
from src.report.digest import Digest, build_digest
from src.runs.runresult import format_result

logger = logging.getLogger(__name__)


def _progress(line: str) -> None:
    """Stream one progress line to stdout (captured into the run's output.log)."""
    print(line, flush=True)


def _emit_result(payload: dict[str, object]) -> None:
    """Print the final structured result sentinel the webapp parses."""
    print(format_result(payload), flush=True)


def _build_connectors(config: Config) -> list[ConnectorBinding]:
    try:
        return build_connectors(config)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def _cmd_status(conn: sqlite3.Connection, config: Config) -> int:
    bindings = _build_connectors(config)
    chats = store.list_chats(conn)
    monitored = sum(1 for c in chats if c["status"] == "monitored")
    print(f"DB:         {config.db_path}")
    for binding in bindings:
        cstatus = binding.connector.connect()
        binding.connector.stop()
        print(
            f"Source:     {binding.source} / {cstatus.name} "
            f"(connected={cstatus.connected}) — {cstatus.detail}"
        )
    print(f"Classifier: {config.classifier}")
    print(f"Chats:      {len(chats)} discovered, {monitored} monitored")
    return 0


def _cmd_ingest(conn: sqlite3.Connection, config: Config) -> int:
    synced = sync_sources(
        conn, _build_connectors(config), operation="ingest", progress=_progress
    )
    delta = synced.delta
    print(f"Ingested {delta.chats_seen} chats, {delta.messages_added} new messages.")
    for source, error in synced.source_errors:
        print(f"  ! {source} failed: {error}", file=sys.stderr)
    return 1 if synced.source_errors else 0


def _cmd_chats(conn: sqlite3.Connection, recent: bool, limit: int | None) -> int:
    chats = store.list_chats(conn, order_by_recent=recent)
    if not chats:
        print("No chats yet. Run 'wr ingest' first.")
        return 0
    shown = chats[:limit] if limit else chats
    for c in shown:
        last = (c["last_message_at"] or "")[:16].replace("T", " ")
        alias = c["alias"]
        label = f"{alias} ({c['display_name']})" if alias else c["display_name"]
        print(f"[{c['id']:>4}] {c['status']:<10} {last:<16}  {label}")
    if limit and len(chats) > limit:
        print(f"… {len(chats) - limit} more (showing {limit} of {len(chats)}).")
    return 0


def _cmd_set_status(conn: sqlite3.Connection, chat_id: int, status: str) -> int:
    if store.set_chat_status(conn, chat_id, status):
        msg = f"Chat {chat_id} set to {status}."
        if status == "monitored" and store.baseline_cursor(conn, chat_id):
            msg += " Cursor baselined to latest — only new messages will be reviewed."
        print(msg)
        return 0
    print(f"No chat with id {chat_id}.")
    return 1


def _cmd_review(conn: sqlite3.Connection, config: Config, dry_run: bool) -> int:
    """The process verb: scan's traced analysis loop with no sync stage.

    ``--dry-run`` here only withholds the digest — unlike ``scan``'s own
    ``--dry-run``, cursors still advance (``scan(mode="process")`` always does,
    per its own ``deliver=False`` contract).
    """
    classifier = build_stage2_classifier(config.classifier, config.hub, config.children)
    outcome = scan(
        conn, config, mode="process", classifier=classifier, deliver=not dry_run,
        progress=_progress,
    )

    for chat_id, err in outcome.errors:
        print(f"  ! chat {chat_id} skipped (cursor not advanced): {err}", file=sys.stderr)
    _emit_result(scan_outcome_to_dict(outcome))
    return (
        1
        if outcome.aborted or not run_delivery_ok(outcome.notification_status)
        else 0
    )


def _cmd_scan(
    conn: sqlite3.Connection, config: Config, dry_run: bool, days: int | None
) -> int:
    """Unified pipeline: sync -> Stage 1 -> Stage 2 -> digest -> deliver, with a trace."""
    mode: Mode = "dry_run" if dry_run else "live"
    connectors = None if dry_run else _build_connectors(config)
    outcome = scan(
        conn,
        config,
        mode=mode,
        days=days,
        connectors=connectors,
        progress=_progress,
    )

    for chat_id, err in outcome.errors:
        print(f"  ! chat {chat_id} skipped (cursor not advanced): {err}", file=sys.stderr)
    _emit_result(scan_outcome_to_dict(outcome))
    return (
        1
        if outcome.aborted
        or not run_delivery_ok(outcome.notification_status)
        or outcome.source_errors
        else 0
    )


def _cmd_resync(conn: sqlite3.Connection, config: Config) -> int:
    """Incremental upsert from the connector buffer (the Resync action)."""
    connectors = _build_connectors(config)
    _progress("▶ resync starting — pulling latest from the connector buffer")
    try:
        # Liveness gate: self-heal the sidecar if it merely stopped, else
        # abort loudly instead of silently upserting nothing from a dead source.
        outcome = resync(
            conn,
            connectors,
            prepare=lambda source, connector: preflight(
                config,
                connector,
                source=source,
                progress=_progress,
            ),
            gmail_retention_days=config.gmail.retention_days,
            progress=_progress,
            read_timeout_seconds=config.sync_read_timeout,
        )
    except ConnectorOffline as exc:
        _progress(f"✗ resync aborted — all enabled sources offline: {exc}")
        send_alert(config, f"⚠️ Family Radar: resync aborted — source offline ({exc}).")
        _emit_result({"kind": "resync", "ok": False, "error": f"connector offline: {exc}"})
        return 1
    _progress(
        f"✓ resync done — {outcome.chats_added} chats added, "
        f"{outcome.chats_updated} updated, {outcome.messages_added} new messages"
        + (" (no changes)" if outcome.is_noop else "")
    )
    for source, error in outcome.source_errors:
        _progress(f"⚠ {source} sync failed — {error}; its cursors were not advanced")
    _emit_result(resync_outcome_to_dict(outcome))
    return 1 if outcome.source_errors else 0


def _cmd_reprocess(conn: sqlite3.Connection, config: Config, confirm: bool) -> int:
    """Full cache rebuild preserving operator state (the guarded Reprocess action)."""
    if not confirm:
        print(
            "reprocess is destructive (run history resets). Re-run with --confirm.",
            file=sys.stderr,
        )
        return 2
    connectors = _build_connectors(config)
    _progress("▶ reprocess starting — backing up DB, then rebuilding from the buffer")
    outcome = reprocess(
        conn,
        connectors,
        config.db_path,
        prepare=lambda source, connector: preflight(
            config,
            connector,
            source=source,
            progress=_progress,
        ),
    )
    _progress(f"  • backed up to {outcome.backup_path}")
    _progress(
        f"✓ reprocess done — {outcome.chats_after} chats / {outcome.messages_after} msgs; "
        f"preserved {outcome.monitored_preserved} monitored, "
        f"{outcome.ignored_preserved} ignored, {outcome.aliases_preserved} aliases"
        + (f"; {len(outcome.unmapped)} unmapped" if outcome.unmapped else "")
    )
    _emit_result(reprocess_outcome_to_dict(outcome))
    return 0


def _deliver(
    conn: sqlite3.Connection, config: Config, run_id: int, digest: Digest
) -> tuple[str, int]:
    """Deliver a run's digest, recording the outcome. Returns (status, exit_code)."""
    status, detail = deliver_digest(conn, config, run_id, digest)
    if status == DELIVERY_FAILED:
        print(f"Delivery failed (retry with 'wr notify'): {detail}", file=sys.stderr)
        return status, 1
    if status == DELIVERY_SKIPPED:
        print("Notifier is 'none' — digest recorded as skipped (set WR_NOTIFIER=telegram).",
              file=sys.stderr)
        return status, 0
    print(f"Digest delivered via {config.notifier}.", file=sys.stderr)
    return status, 0


def _cmd_notify(conn: sqlite3.Connection, config: Config, run_id: int | None) -> int:
    """Message piece: (re)deliver the digest for a run — the latest by default."""
    rid = run_id if run_id is not None else store.latest_run_id(conn)
    if rid is None:
        print("No review run to deliver. Run 'wr review' first.", file=sys.stderr)
        _emit_result({"kind": "notify", "ok": False, "error": "no run to deliver"})
        return 1
    digest = build_digest(conn, rid)
    if not digest.has_actionable_items:
        _progress(f"notify: run {rid} has no actionable items — nothing to deliver")
        _emit_result(
            {"kind": "notify", "ok": True, "run_id": rid, "notification_status": DELIVERY_NONE}
        )
        return 0
    _progress(f"▶ message starting — delivering digest for run {rid}")
    status, rc = _deliver(conn, config, rid, digest)
    _progress(f"✓ message done — notify {status}")
    _emit_result(
        {
            "kind": "notify",
            "ok": status != DELIVERY_FAILED,
            "run_id": rid,
            "notification_status": status,
            "telegram_text": digest.to_telegram_text(),
        }
    )
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wr", description="Family Radar (read-only).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show connector and DB status")
    sub.add_parser("ingest", help="ingest chats and messages from the connector")
    p_chats = sub.add_parser("chats", help="list discovered chats")
    p_chats.add_argument(
        "--recent", action="store_true", help="order by most recent message first"
    )
    p_chats.add_argument("--limit", type=int, default=None, help="show only the first N chats")

    p_mon = sub.add_parser("monitor", help="mark a chat as monitored")
    p_mon.add_argument("chat_id", type=int)
    p_ign = sub.add_parser("ignore", help="mark a chat as ignored")
    p_ign.add_argument("chat_id", type=int)

    p_rev = sub.add_parser("review", help="review monitored chats since the last cursor")
    p_rev.add_argument(
        "--dry-run", action="store_true", help="print the digest without delivering it"
    )

    p_scan = sub.add_parser(
        "scan", help="unified sync -> analyze -> digest -> notify, with a full audit trace"
    )
    p_scan.add_argument(
        "--dry-run",
        action="store_true",
        help="replay stored messages with no connector, no delivery, no cursor advance",
    )

    p_survey = sub.add_parser(
        "gmail-survey",
        help="propose Gmail taxonomy/rules from a bounded whitelisted sample",
    )
    p_survey.add_argument(
        "--days", type=int, default=60, help="bounded Gmail lookback window (default: 60)"
    )
    p_survey.add_argument(
        "--max-messages",
        type=int,
        default=100,
        help="maximum full email bodies sent to the local hub (default: 100)",
    )
    p_scan.add_argument(
        "--days", type=int, default=None, help="dry-run: only replay messages from the last N days"
    )

    p_notify = sub.add_parser("notify", help="(re)deliver a run's digest (latest by default)")
    p_notify.add_argument(
        "--run", type=int, default=None, help="run id to deliver (default: latest)"
    )

    sub.add_parser(
        "resync", help="incremental upsert of chats/messages from the connector buffer"
    )
    p_reproc = sub.add_parser(
        "reprocess",
        help="rebuild the local cache from the buffer (destructive; preserves operator state)",
    )
    p_reproc.add_argument(
        "--confirm",
        action="store_true",
        help="required: acknowledge that run history resets before rebuilding",
    )

    p_cal = sub.add_parser(
        KIND_CALENDAR_SCAN, help="daily family calendar-conflict scan"
    )
    p_cal.add_argument(
        "--dry-run",
        action="store_true",
        help="run fully but never send an alert (the run row itself is recorded)",
    )
    p_cal.add_argument(
        "--force",
        action="store_true",
        help="run even before family.run_hour (an explicit, human-requested fire)",
    )
    p_traffic = sub.add_parser(
        KIND_TRAFFIC_CHECK, help="traffic-jam check for upcoming commutes"
    )
    p_traffic.add_argument(
        "--dry-run",
        action="store_true",
        help="run fully but never send an alert (the run row itself is recorded)",
    )
    sub.add_parser("tray", help="run the system-tray surface that owns the admin webapp")
    return parser


def _local_now() -> datetime:
    """This process's one wall-clock reading, in the machine's local zone.

    Read once per family check and passed everywhere it is needed, so an
    hour gate and the runner it guards can never disagree about what time it
    is — and so a test can pin the clock at a single seam instead of patching
    :mod:`datetime` itself.
    """
    return datetime.now().astimezone()


def _cmd_family_check(
    conn: sqlite3.Connection, config: Config, kind: str, dry_run: bool, force: bool = False
) -> int:
    """Run one family check, recording it as a run row like any other kind.

    The run record is what makes a scheduled (App Launcher) execution visible in
    the Audit tab — the check itself never touches the message store.

    Two self-skips guard the two verbs, both before any run row is opened and
    both reported as their own ``skipped`` state — never as a success, never as
    an error: ``traffic-check``'s cadence window and ``calendar-scan``'s
    ``family.run_hour``. ``force`` exempts the latter and is set by every
    explicitly human-requested fire.
    """
    import json

    now = _local_now()
    skip_reason: str | None = None
    if kind == KIND_TRAFFIC_CHECK and not dry_run:
        skip_reason = traffic_check.traffic_cadence_skip_reason(conn, config)
    elif kind == KIND_CALENDAR_SCAN and not force:
        skip_reason = calendar_scan.calendar_run_hour_skip_reason(config, now=now)
    if skip_reason is not None:
        _progress(f"⏭ {kind} skipped — {skip_reason}")
        _emit_result({"kind": kind, "status": "skipped", "reason": skip_reason})
        return 0

    # A check killed before it could finalize its row (Job timeout, restart,
    # reboot) cannot clean up after itself, so each fire first sweeps the rows
    # earlier fires left at `running`.
    store.reconcile_stale_runs(conn)
    run_id = store.start_run(conn, mode="dry_run" if dry_run else "live", kind=kind)
    if kind == KIND_CALENDAR_SCAN:
        runner = calendar_scan.run_calendar_scan
    else:
        runner = traffic_check.run_traffic_check
    try:
        logger.info("🌐 %s run %s: running the check", kind, run_id)
        payload = runner(config, now=now, dry_run=dry_run, run_id=run_id)
    except (FileNotFoundError, RuntimeError) as exc:
        _progress(f"❌ {kind} failed: {exc}")
        store.finish_run_summary(conn, run_id, store.STATUS_FAILED, None, error=str(exc))
        _emit_result({"kind": kind, "status": "error", "error": str(exc), "run_id": run_id})
        return 1
    except Exception as exc:
        # Anything else (a network error, a malformed payload) must not leave the
        # row `running`. Record it, then let it propagate so the process still
        # exits non-zero with its traceback.
        logger.error("❌ %s run %s failed unexpectedly: %r", kind, run_id, exc)
        store.finish_run_summary(
            conn, run_id, store.STATUS_FAILED, None, error=f"{type(exc).__name__}: {exc}"
        )
        raise
    except BaseException as exc:
        # Interrupt / termination: nobody observed an outcome, so neither `failed`
        # nor `completed` is true.
        logger.warning(
            "⚠️ %s run %s interrupted (%s); recording it abandoned",
            kind, run_id, type(exc).__name__,
        )
        store.abandon_run(conn, run_id, f"abandoned: interrupted ({type(exc).__name__})")
        raise
    payload["run_id"] = run_id
    if kind == KIND_CALENDAR_SCAN:
        _progress(
            f"📅 calendar-scan: {payload['status']} — "
            f"{len(payload.get('conflicts', []))} conflict(s), "
            f"{len(payload.get('missing_locations', []))} missing location(s)"
            + (" [dry-run]" if dry_run else "")
        )
        # The progress line is the operator-visible summary on the terminal and in
        # a captured run; the reconciled plan is otherwise only in the persisted
        # run payload.
        for line in format_travel_blocks_progress(payload.get("travel_blocks") or {}):
            _progress(line)
    else:
        # "N route(s) checked" counts only priced legs: a coverage number that
        # silently counted legs that established nothing about the road is how
        # you end up trusting a check that has not been running. The unpriced
        # half is reported separately and named only when there is one.
        priced, unpriced = count_legs(payload.get("checked"))
        _progress(
            f"🚗 traffic-check: {payload['status']} — "
            f"{priced} route(s) priced"
            + (f", {unpriced} not priced" if unpriced else "")
            + f", {payload.get('alerts', 0)} alert(s)"
            + (" [dry-run]" if dry_run else "")
        )
    status = (
        store.STATUS_FAILED if payload.get("status") == "error" else store.STATUS_COMPLETED
    )
    store.finish_run_summary(
        conn,
        run_id,
        status,
        json.dumps(payload, ensure_ascii=False),
        error=payload.get("error"),
    )
    _emit_result(payload)
    return 1 if status == store.STATUS_FAILED else 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")

    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    args = build_parser().parse_args(argv)

    # The tray owns the webapp lifecycle, not the message store — no DB needed.
    if args.command == "tray":
        from app.tray.tray import run_tray

        return run_tray()

    configure_file_logging("cli")
    started = time.monotonic()
    budget = stack_watchdog.armed_budget()
    logger.info(
        "▶ cli %s start (pid %d, stack dump %s)",
        args.command, os.getpid(), f"after {budget:.0f}s" if budget else "off",
    )

    # Everything below is wrapped so a run launched here — a terminal, or an App
    # Launcher Job — writes the same output-bearing run record the webapp writes
    # for the runs it spawns. A no-op for verbs that record no run, and
    # for a process the webapp is already capturing. Installed after the UTF-8
    # reconfigure above so the tee wraps streams that are already UTF-8.
    exit_code = runlog.run_captured(args.command, raw_argv, lambda: _run_command(args))
    logger.info(
        "■ cli %s exit %d after %.1fs", args.command, exit_code, time.monotonic() - started
    )
    return exit_code


def _run_command(args: argparse.Namespace) -> int:
    """Dispatch one parsed command. Split out of :func:`main` so the whole of it —
    config load included — runs inside the output capture."""
    config = load_config()
    if args.command == "gmail-survey":
        try:
            run_gmail_survey(
                config,
                days=args.days,
                max_messages=args.max_messages,
                progress=_progress,
            )
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            print(f"Gmail survey failed: {exc}", file=sys.stderr)
            return 1
        return 0

    logger.info("🗄 cli %s opening the DB", args.command)
    conn = store.connect(config.db_path)
    try:
        # Family checks never touch the message store, but they
        # record a run row so scheduled executions are visible in the Audit tab.
        if args.command in FAMILY_KINDS:
            # `--force` exists only on `calendar-scan`; traffic-check's own
            # self-skip is exempted by `--dry-run` instead.
            return _cmd_family_check(
                conn, config, args.command, args.dry_run, getattr(args, "force", False)
            )
        if args.command == "status":
            return _cmd_status(conn, config)
        if args.command == "ingest":
            return _cmd_ingest(conn, config)
        if args.command == "chats":
            return _cmd_chats(conn, args.recent, args.limit)
        if args.command == "monitor":
            return _cmd_set_status(conn, args.chat_id, "monitored")
        if args.command == "ignore":
            return _cmd_set_status(conn, args.chat_id, "ignored")
        if args.command == "review":
            return _cmd_review(conn, config, args.dry_run)
        if args.command == "scan":
            return _cmd_scan(conn, config, args.dry_run, args.days)
        if args.command == "notify":
            return _cmd_notify(conn, config, args.run)
        if args.command == "resync":
            return _cmd_resync(conn, config)
        if args.command == "reprocess":
            return _cmd_reprocess(conn, config, args.confirm)
    finally:
        conn.close()
    return 2


if __name__ == "__main__":
    stack_watchdog.arm_for_argv(sys.argv)
    raise SystemExit(main())
