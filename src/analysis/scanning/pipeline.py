"""Unified scan pipeline — the single callable App Launcher's Jobs tab fires.

``scan`` collapses the ingest -> Stage 1 (keyword prefilter) -> Stage 2 (LLM) ->
digest -> deliver flow into one process, and writes a full per-run audit trace so
every decision is inspectable. A missed important message is a real failure, so
for any run we can answer: what was synced, what passed the keyword stage, what
prompt went to the LLM, what it returned, and what was delivered.

Three modes:

- **live:** sync *all* chats from the connector (monitored and not), then analyze
  only monitored deltas since each cursor, deliver one digest, and advance each
  cursor ONLY after its analysis + trace are persisted — preserving the
  read-only, retry-safe guarantee of the review engine.
- **dry_run:** no connector; replay messages already in SQLite (optionally
  windowed to the last ``days``), ignoring the cursor. Advance no cursor and
  deliver nothing, but still build the would-be digest and record the full trace.
- **process:** the ``wr review`` verb — no connector, no sync: analyze
  monitored deltas since each cursor exactly as ``live`` does (same Stage 1/2
  gate, same trace, same reminder creation, same cursor advance), skipping only
  the sync/transcription/tripwire phases a live scan owns. ``deliver=False``
  (the verb's own ``--dry-run``) still advances cursors — it only withholds the
  digest, unlike ``dry_run`` mode above which touches no cursor at all.

The pipeline owns Stage 1 itself and calls a Stage-2 :class:`TracedClassifier`
(stub offline by default; the hub when configured), so the funnel and the trace
are complete regardless of which classifier runs.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from src.analysis.classify.classifier import (
    ClassificationOutcome,
    ClassifierUnavailable,
    TracedClassifier,
    build_stage2_classifier,
)
from src.analysis.classify.contract import AnalysisResult, ContractError, parse_analysis
from src.analysis.classify.keywords import KeywordSignal, has_actionable_signal
from src.analysis.classify.tripwire import TripwireScan, scan_tripwire
from src.analysis.reminders import (
    build_client as build_calendar_client,
)
from src.analysis.reminders import (
    create_reminder_event,
    is_eligible,
)
from src.analysis.scanning.review import (
    advance_family_cursors,
    hold_back_if_transcribing,
    note_delta_funnel,
    persist_analysis_result,
    recent_alert_context,
    send_classifier_abort_alert,
)
from src.analysis.scanning.source_funnel import (
    SourceFunnel,
    ensure_source_funnel,
    source_funnels_dict,
    source_funnels_json,
    sync_status_of,
)
from src.analysis.scanning.trace import write_trace
from src.analysis.transcription import run_transcription_phase
from src.config import Config
from src.connector.base import ConnectorStatus, MessageConnector
from src.connector.factory import ConnectorBinding, build_connectors
from src.connector.preflight import ConnectorOffline, preflight
from src.connector.sidecar import release_compaction_backup
from src.db import store
from src.db.delivery_status import (
    DELIVERY_CLASSIFIER_OFFLINE,
    DELIVERY_OFFLINE,
    DELIVERY_SENT,
    run_delivery_ok,
    withheld_status,
)
from src.db.sync import sync_sources
from src.delivery.alert import send_alert
from src.delivery.digest import deliver_digest
from src.google_access import EventsCalendar
from src.models import StoredMessage
from src.report.digest import Digest, DigestItem, build_digest, render_item
from src.runs.progress import Progress, emit
from src.task_os.auto_export import export_actionable

logger = logging.getLogger(__name__)

Mode =Literal["live", "dry_run", "process"]

_NOT_ACTIONABLE = AnalysisResult(
    action_required=False,
    priority=None,
    summary=None,
    suggested_next_action=None,
    deadline=None,
    confidence=None,
    evidence_message_ids=[],
)


@dataclass
class ScanOutcome:
    """The funnel of one scan run, mirroring the persisted ``review_runs`` counters."""

    run_id: int
    mode: Mode
    chats_synced: int = 0
    messages_synced: int = 0
    chats_monitored: int = 0
    chats_with_delta: int = 0
    # Total messages across every chat whose delta was *successfully* recorded
    # this run — Stage 1 reject or Stage 2 success, never a contract error or an
    # aborted chat. A finer grain than ``chats_with_delta``, available for
    # every mode.
    messages_processed: int = 0
    transcriptions: int = 0
    stage1_passed: int = 0
    stage2_llm_calls: int = 0
    actionable: int = 0
    # Messages sent to task-os's Inbox by ``task_os.auto_export`` this run.
    tasks_exported: int = 0
    tripwire_scanned: int = 0
    tripwire_hits: int = 0
    tripwire_truncated: bool = False
    tripwire_nudge_status: str = "disabled"
    notification_status: str = "none"
    # True when Stage 2 became unreachable mid-run: the run is recorded as
    # failed even though the alerts saved before the abort are still delivered.
    aborted: bool = False
    errors: list[tuple[int, str]] = field(default_factory=list)
    source_errors: list[tuple[str, str]] = field(default_factory=list)
    source_funnels: dict[str, SourceFunnel] = field(default_factory=dict)
    digest: Digest | None = None


def _advance(
    conn: sqlite3.Connection,
    mode: Mode,
    chat_id: int,
    delta: list[StoredMessage],
    summary: str | None,
) -> None:
    """Advance the family's per-member cursors after persistence (live + process).

    The merged delta spans the head and any linked children; each keeps its own
    ingestion-id cursor, so advancement is grouped by origin chat rather
    than a single high-water mark. Dry-run advances nothing — it replays the
    same stored messages on every call, which would otherwise mean the next
    replay never sees them again.
    """
    if mode == "dry_run":
        return
    advance_family_cursors(conn, chat_id, delta, summary)


def _sync(
    conn: sqlite3.Connection,
    config: Config,
    bindings: list[ConnectorBinding],
    outcome: ScanOutcome,
    progress: Progress | None = None,
) -> set[str]:
    """Pull all chats + messages from the connector into the store (live mode)."""
    synced = sync_sources(
        conn,
        bindings,
        operation="scan",
        prepare=lambda source, connector: preflight(
            config,
            connector,
            source=source,
            progress=progress,
        ),
        gmail_retention_days=config.gmail.retention_days,
        progress=progress,
        read_timeout_seconds=config.sync_read_timeout,
    )
    delta = synced.delta
    outcome.source_errors.extend(synced.source_errors)
    outcome.chats_synced += delta.chats_seen
    outcome.messages_synced += delta.messages_added
    for result in synced.results:
        source_funnel = ensure_source_funnel(outcome.source_funnels, result.source)
        source_funnel.sync_status = sync_status_of(ok=result.ok)
        source_funnel.sync_error = result.error
        source_funnel.chats_synced = result.delta.chats_seen
        source_funnel.messages_synced = result.delta.messages_added
    for source, error in synced.source_errors:
        emit(progress, f"⚠ {source} sync failed — {error}; its cursors are held")
    emit(
        progress,
        f"✓ synced {outcome.chats_synced} chats ({delta.chats_added} new) / "
        f"{outcome.messages_synced} new messages",
    )
    return synced.successful_sources


def _abort_offline(
    conn: sqlite3.Connection,
    config: Config,
    outcome: ScanOutcome,
    exc: ConnectorOffline,
    progress: Progress | None,
) -> ScanOutcome:
    """Finalize a live run that aborted because the source was offline.

    Records the run as failed with an empty funnel (no chats synced, no cursor
    advanced — the read-only guarantee holds since nothing was read or analysed),
    and best-effort alerts the notification channel so a scheduled run that would
    otherwise look green still reaches the operator.
    """
    outcome.notification_status = DELIVERY_OFFLINE
    outcome.errors.append((0, str(exc)))
    emit(progress, f"✗ aborted — all enabled sources offline: {exc}")
    alert_status, _ = send_alert(
        config,
        f"⚠️ Family Radar: live scan aborted — all sources offline ({exc}). "
        "No messages were checked. Restore at least one enabled source.",
        run_id=outcome.run_id,
    )
    emit(progress, f"• offline alert: {alert_status}")
    store.finish_run(
        conn,
        outcome.run_id,
        store.STATUS_FAILED,
        0,
        funnel=store.RunFunnel(
            chats_synced=0,
            messages_synced=0,
            chats_monitored=0,
            stage1_passed=0,
            stage2_llm_calls=0,
            actionable=0,
            notification_status=DELIVERY_OFFLINE,
            source_funnel_json=source_funnels_json(outcome.source_funnels),
        ),
    )
    return outcome


def _unanalysed_after_abort(
    conn: sqlite3.Connection,
    config: Config,
    outcome: ScanOutcome,
    failed_chat: sqlite3.Row,
    remaining: list[sqlite3.Row],
    *,
    mode: Mode,
    days: int | None,
    successful_sources: set[str],
) -> list[str]:
    """Names of the chats a classifier abort left unanalysed, cursors held.

    The chat whose classify call hit the dead hub, plus every later monitored
    chat that has a delta waiting. Chats analysed before the abort are done and
    are not listed. ``chats_with_delta`` is raised to cover the later ones so
    the run row counts every chat that had work.
    """
    names = [str(failed_chat["display_name"])]
    for chat in remaining:
        delta = _chat_delta(
            conn, config, int(chat["id"]),
            mode=mode, days=days, successful_sources=successful_sources,
        )
        if delta:
            outcome.chats_with_delta += 1
            names.append(str(chat["display_name"]))
    return names


def _run_tripwire(
    conn: sqlite3.Connection,
    config: Config,
    outcome: ScanOutcome,
    progress: Progress | None,
) -> TripwireScan:
    """Run the additive Stage-1-only discovery pass and optional weekly nudge."""
    result = scan_tripwire(conn, config.tripwire)
    outcome.tripwire_scanned = result.scanned_messages
    outcome.tripwire_hits = len(result.hits)
    outcome.tripwire_truncated = result.truncated
    emit(
        progress,
        f"• tripwire: scanned {result.scanned_messages} recent unmonitored message(s), "
        f"found {len(result.hits)} chat(s)" + (" (bounded)" if result.truncated else ""),
    )
    if not config.tripwire.telegram_nudge_enabled:
        return result
    if not result.hits:
        outcome.tripwire_nudge_status = "no_hits"
        return result

    now = datetime.now(UTC)
    last_raw = store.last_tripwire_nudge_at(conn)
    if last_raw:
        try:
            last = datetime.fromisoformat(last_raw)
        except ValueError:
            last = None
            emit(progress, "⚠ tripwire nudge state was invalid; treating it as unsent")
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if last is not None and now - last < timedelta(
            days=config.tripwire.nudge_cadence_days
        ):
            outcome.tripwire_nudge_status = "cadenced"
            return result

    names = [hit.display_name for hit in result.hits[:8]]
    suffix = f" (+{len(result.hits) - len(names)} more)" if len(result.hits) > len(names) else ""
    status, detail = send_alert(
        config,
        f"Family Radar: {len(result.hits)} unmonitored chat(s) matched actionable "
        f"keywords recently: {', '.join(names)}{suffix}. Open Messages → "
        "Chats worth monitoring to review and promote them.",
    )
    outcome.tripwire_nudge_status = status
    if status == DELIVERY_SENT:
        store.mark_tripwire_nudge_sent(conn, now.isoformat(timespec="seconds"))
        emit(progress, "• tripwire weekly nudge: sent")
    else:
        emit(progress, f"⚠ tripwire weekly nudge: {status}" + (f" — {detail}" if detail else ""))
    return result


def _open_scan_run(
    conn: sqlite3.Connection,
    config: Config,
    *,
    mode: Mode,
    days: int | None,
    progress: Progress | None,
) -> ScanOutcome:
    """Start the run row; everything after this is covered by :func:`scan`'s exit handling."""
    emit(
        progress,
        "▶ process starting — analyzing monitored chats since last cursor"
        if mode == "process"
        else f"▶ scan [{mode}] starting" + (f" (last {days} days)" if days else ""),
    )
    # A run killed before it could finalize its row cannot clean up after itself,
    # so each run first sweeps the rows whose owner process is gone.
    store.reconcile_stale_runs(conn)
    run_id = store.start_run(
        conn, mode=mode, params_json=json.dumps({"days": days}),
        kind="process" if mode == "process" else "scan",
    )
    outcome = ScanOutcome(run_id=run_id, mode=mode)
    for source in config.sources:
        ensure_source_funnel(outcome.source_funnels, source)
    return outcome


def _resolve_stage2(
    config: Config,
    *,
    mode: Mode,
    classifier: TracedClassifier | None,
    calendar_client: EventsCalendar | None,
    progress: Progress | None,
) -> tuple[TracedClassifier, EventsCalendar | None]:
    """Resolve the Stage-2 classifier and the reminder client."""
    stage2 = classifier if classifier is not None else build_stage2_classifier(
        config.classifier, config.hub, config.children
    )
    if (
        calendar_client is None
        and mode in ("live", "process")
        and config.family.reminder_calendar_id
    ):
        try:
            calendar_client = build_calendar_client(config.calendar)
        except (FileNotFoundError, RuntimeError) as exc:
            emit(progress, f"⚠ calendar reminders disabled: {exc}")
    return stage2, calendar_client


def _live_bindings(
    config: Config,
    connector: MessageConnector | None,
    connectors: list[ConnectorBinding] | None,
) -> list[ConnectorBinding]:
    if connectors is not None:
        return connectors
    if connector is not None:
        return [ConnectorBinding(source="whatsapp", connector=connector)]
    return build_connectors(config)


def _sync_or_offline(
    conn: sqlite3.Connection,
    config: Config,
    bindings: list[ConnectorBinding],
    outcome: ScanOutcome,
    progress: Progress | None,
) -> set[str]:
    """Sync every source; raise :class:`ConnectorOffline` when none came up."""
    successful_sources = _sync(conn, config, bindings, outcome, progress)
    if not successful_sources:
        detail = "; ".join(f"{source}: {error}" for source, error in outcome.source_errors)
        raise ConnectorOffline(
            ConnectorStatus(name="all_sources", connected=False, detail=detail)
        )
    return successful_sources


def _chat_delta(
    conn: sqlite3.Connection,
    config: Config,
    chat_id: int,
    *,
    mode: Mode,
    days: int | None,
    successful_sources: set[str],
) -> list[StoredMessage]:
    """The messages of one monitored chat this run should analyse."""
    delta = (
        store.family_delta_replay(conn, chat_id, since_days=days)
        if mode == "dry_run"
        else store.family_delta_since_cursor(conn, chat_id)
    )
    if mode == "live":
        # A failed source may have older cached messages waiting. Excluding
        # those messages from this run ensures _advance only moves cursors
        # for sources that were confirmed live and successfully synced.
        source_by_chat: dict[int, str | None] = {}
        filtered_delta: list[StoredMessage] = []
        for message in delta:
            if message.chat_id not in source_by_chat:
                chat_row = store.get_chat(conn, message.chat_id)
                source_by_chat[message.chat_id] = (
                    str(chat_row["source"]) if chat_row is not None else None
                )
            if source_by_chat[message.chat_id] in successful_sources:
                filtered_delta.append(message)
        delta = filtered_delta
    # Hold the live delta before any voice note still awaiting transcription so
    # it is never analysed as a placeholder and the cursor never skips it.
    # Gated on the feature flag: disabled → voice notes are ordinary messages.
    return hold_back_if_transcribing(
        delta, mode != "dry_run" and config.transcription.enabled
    )


def _reject_at_stage1(
    conn: sqlite3.Connection,
    outcome: ScanOutcome,
    source_funnel: SourceFunnel,
    chat_id: int,
    *,
    mode: Mode,
    source: str,
    signal: KeywordSignal,
    delta: list[StoredMessage],
) -> None:
    """Stage 1 gate: record a not-actionable verdict without an LLM call."""
    source_funnel.stage1_rejected += 1
    store.insert_analysis_item(
        conn,
        outcome.run_id,
        chat_id,
        action_required=False,
        priority=None,
        summary=None,
        suggested_next_action=None,
        deadline=None,
        confidence=None,
        evidence_message_ids_json=json.dumps([]),
    )
    write_trace(
        conn, outcome.run_id, chat_id,
        source=source, signal=signal, delta=delta, outcome=None,
        result=_NOT_ACTIONABLE,
        final_action="not_actionable", telegram_text=None, error=None,
    )
    outcome.messages_processed += len(delta)
    _advance(conn, mode, chat_id, delta, None)
    if mode in ("live", "process"):
        source_funnel.cursors_advanced += 1


def _contract_failure(co: ClassificationOutcome, exc: ContractError) -> tuple[str, str]:
    """The trace ``final_action`` and error text for an unparseable Stage-2 answer.

    A budget overrun (stop_reason == 'max_tokens') is recorded as a distinct,
    self-explanatory state rather than a generic contract error, so a model swap
    that silently zeroes out classification is obvious in the trace.
    """
    if co.stop_reason == "max_tokens":
        return "llm_truncated", (
            "model hit max_tokens before emitting parseable JSON "
            f"(raw {len(co.raw_response or '')} chars) — use a model that "
            "answers with JSON directly or raise hub.max_tokens"
        )
    return "contract_error", str(exc)


def _create_reminder_if_eligible(
    conn: sqlite3.Connection,
    config: Config,
    calendar_client: EventsCalendar | None,
    chat: sqlite3.Row,
    *,
    mode: Mode,
    item_id: int,
    result: AnalysisResult,
) -> None:
    # Additive only — never touches the Telegram digest path.
    # live + process only: dry-run replays the same messages every call, which
    # would otherwise mint a fresh duplicate event each time. The
    # reminder-calendar check guards even an injected client (tests) against
    # writing to an unconfigured (empty-string) calendar id.
    if (
        mode in ("live", "process")
        and calendar_client is not None
        and config.family.reminder_calendar_id
        and is_eligible(result)
    ):
        create_reminder_event(
            conn,
            calendar_client,
            calendar_id=config.family.reminder_calendar_id,
            family=config.family,
            chat_id=int(chat["id"]),
            item_id=item_id,
            chat_display_name=chat["display_name"],
            result=result,
        )


def _actionable_text(chat: sqlite3.Row, result: AnalysisResult) -> str:
    return render_item(
        DigestItem(
            chat=chat["display_name"],
            priority=result.priority,
            summary=result.summary,
            suggested_next_action=result.suggested_next_action,
            deadline=result.deadline,
            deadline_date=result.deadline_date,
            confidence=result.confidence,
            evidence_message_ids=result.evidence_message_ids,
            prep_complexity=result.prep_complexity,
        )
    )


def _tally_verdict(
    outcome: ScanOutcome,
    source_funnel: SourceFunnel,
    chat: sqlite3.Row,
    result: AnalysisResult,
) -> tuple[str, str | None]:
    """Count an actionable verdict in the funnels; return ``(final_action, digest text)``."""
    if not result.action_required:
        return "not_actionable", None
    outcome.actionable += 1
    source_funnel.actionable += 1
    return "actionable", _actionable_text(chat, result)


def _analyze_chat(
    conn: sqlite3.Connection,
    config: Config,
    stage2: TracedClassifier,
    calendar_client: EventsCalendar | None,
    outcome: ScanOutcome,
    chat: sqlite3.Row,
    delta: list[StoredMessage],
    *,
    mode: Mode,
    progress: Progress | None,
) -> ClassifierUnavailable | None:
    """Run Stage 1 and Stage 2 on one chat's delta and persist the verdict.

    Returns the error when the run must stop (Stage 2 unreachable; this chat's
    cursor is held), else ``None`` so the scan moves on to the next chat.
    """
    run_id = outcome.run_id
    chat_id = int(chat["id"])
    source = str(chat["source"])
    source_funnel = note_delta_funnel(outcome.source_funnels, source, len(delta))
    signal = has_actionable_signal(delta, source)
    if not signal.matched:
        _reject_at_stage1(
            conn, outcome, source_funnel, chat_id,
            mode=mode, source=source, signal=signal, delta=delta,
        )
        return None

    outcome.stage1_passed += 1
    source_funnel.stage1_passed += 1
    emit(
        progress,
        f"  • {chat['display_name']}: {len(delta)} new msg(s) passed Stage 1 "
        f"(keywords: {', '.join(signal.roots) or 'n/a'}) → Stage 2",
    )
    prior = recent_alert_context(
        conn, chat_id, since_days=config.hub.recent_alert_days, exclude_run_id=run_id
    )
    try:
        co = stage2.classify_traced(
            chat["display_name"], delta, prior, source=source
        )
    except ClassifierUnavailable as exc:
        # Whole-run condition, not a per-chat one: every remaining chat would
        # hit the same dead hub, so stop once instead of looping through a
        # timeout per chat.
        outcome.errors.append((chat_id, str(exc)))
        return exc
    if co.llm_called:
        outcome.stage2_llm_calls += 1
        source_funnel.llm_calls += 1

    try:
        result = parse_analysis(co.raw_output)
    except ContractError as exc:
        # Do NOT persist an analysis item or advance the cursor: the same
        # delta is retried next run. The trace still captures the failure.
        final_action, error = _contract_failure(co, exc)
        outcome.errors.append((chat_id, error))
        write_trace(
            conn, run_id, chat_id,
            source=source, signal=signal, delta=delta, outcome=co, result=None,
            final_action=final_action, telegram_text=None, error=error,
        )
        return None

    item_id = persist_analysis_result(conn, run_id, chat_id, result)
    outcome.messages_processed += len(delta)
    _create_reminder_if_eligible(
        conn, config, calendar_client, chat, mode=mode, item_id=item_id, result=result
    )

    final_action, telegram_text = _tally_verdict(outcome, source_funnel, chat, result)
    # live + process only, like reminders: dry-run must stay free of side effects.
    if final_action == "actionable" and mode in ("live", "process"):
        outcome.tasks_exported += export_actionable(
            conn, config.task_os, delta, result.evidence_message_ids
        )
    write_trace(
        conn, run_id, chat_id,
        source=source, signal=signal, delta=delta, outcome=co, result=result,
        final_action=final_action, telegram_text=telegram_text, error=None,
    )
    _advance(conn, mode, chat_id, delta, result.summary)
    if mode in ("live", "process"):
        source_funnel.cursors_advanced += 1
    return None


def _finish_scan(
    conn: sqlite3.Connection,
    config: Config,
    outcome: ScanOutcome,
    *,
    mode: Mode,
    deliver: bool,
    progress: Progress | None,
    unanalysed: list[str] | None = None,
    abort_error: ClassifierUnavailable | None = None,
) -> ScanOutcome:
    """Build the digest, deliver it when due, and close the run row.

    After a classifier abort (``abort_error``), the alerts saved before the hub
    died are still delivered — their cursors already advanced, so nothing else
    would ever send them — and the run is then recorded as ``failed``. The abort
    alert names ``unanalysed``, the chats whose cursors were held. With no
    digest delivered, ``notification_status`` stays ``classifier_offline``.
    """
    run_id = outcome.run_id
    digest = build_digest(conn, run_id)
    outcome.digest = digest

    withheld = withheld_status(
        dry_run=mode == "dry_run", deliver=deliver, has_actionable=digest.has_actionable_items
    )
    delivered = withheld is None
    if withheld is None:
        outcome.notification_status, _ = deliver_digest(conn, config, run_id, digest)
    else:
        outcome.notification_status = withheld

    if abort_error is not None:
        outcome.aborted = True
        if not delivered:
            outcome.notification_status = DELIVERY_CLASSIFIER_OFFLINE
        send_classifier_abort_alert(
            config, abort_error, unanalysed or [], progress=progress
        )
        run_status = store.STATUS_FAILED
    else:
        run_status = (
            store.STATUS_COMPLETED_WITH_ERRORS
            if outcome.errors or outcome.source_errors
            else store.STATUS_COMPLETED
        )
    store.finish_run(
        conn,
        run_id,
        run_status,
        outcome.chats_with_delta,
        funnel=store.RunFunnel(
            chats_synced=outcome.chats_synced,
            messages_synced=outcome.messages_synced,
            chats_monitored=outcome.chats_monitored,
            stage1_passed=outcome.stage1_passed,
            stage2_llm_calls=outcome.stage2_llm_calls,
            actionable=outcome.actionable,
            notification_status=outcome.notification_status,
            transcriptions=outcome.transcriptions,
            source_funnel_json=source_funnels_json(outcome.source_funnels),
        ),
    )
    emit(
        progress,
        f"✓ done — transcribed {outcome.transcriptions}, Stage 1 {outcome.stage1_passed}, "
        f"LLM {outcome.stage2_llm_calls}, actionable {outcome.actionable}, "
        f"notify {outcome.notification_status}",
    )
    return outcome


def scan(
    conn: sqlite3.Connection,
    config: Config,
    *,
    mode: Mode = "live",
    days: int | None = None,
    connector: MessageConnector | None = None,
    connectors: list[ConnectorBinding] | None = None,
    classifier: TracedClassifier | None = None,
    calendar_client: EventsCalendar | None = None,
    deliver: bool = True,
    progress: Progress | None = None,
) -> ScanOutcome:
    """Run one scan: sync (live) -> analyze monitored deltas -> digest -> deliver.

    ``connector`` and ``classifier`` may be injected (tests, alternate wiring);
    otherwise they are built from ``config``. ``days`` windows the dry-run replay.
    ``progress`` receives human-readable stage lines for live output.

    ``calendar_client`` may also be injected (tests); otherwise it is built lazily
    from ``config.calendar.write_token_path`` the first time it's needed, and only
    when ``config.family.reminder_calendar_id`` is configured — an unset reminder
    calendar or a missing/invalid write token both leave it ``None``, which simply
    means no routine-prep reminder events are created this run. Reminder
    creation happens for ``live`` and ``process`` alike: dry-run replays the same
    messages on every call, which would otherwise mint a fresh duplicate event
    each time.

    ``deliver=False`` is the ``process`` verb's own ``--dry-run``: the
    digest is still built and traced, but withheld rather than sent. It has no
    effect on ``dry_run`` mode, which already never delivers.
    """
    outcome = _open_scan_run(conn, config, mode=mode, days=days, progress=progress)
    started = datetime.now(UTC)
    try:
        outcome = _run_scan(
            conn, config, outcome,
            mode=mode, days=days, connector=connector, connectors=connectors,
            classifier=classifier, calendar_client=calendar_client,
            deliver=deliver, progress=progress,
        )
        _release_chats_backup(config, outcome, started)
        return outcome
    except Exception as exc:
        # The row must not stay ``running``: record the failure, then let it
        # propagate so the process still exits non-zero with its traceback.
        logger.error("❌ %s run %s failed unexpectedly: %r", mode, outcome.run_id, exc)
        store.finalize_run(
            conn, outcome.run_id, store.STATUS_FAILED,
            error=f"{type(exc).__name__}: {exc}", chats_reviewed=outcome.chats_with_delta,
        )
        raise
    except BaseException as exc:
        # Interrupt / termination: nobody observed an outcome, so neither
        # ``failed`` nor ``completed`` is true.
        logger.warning(
            "⚠️ %s run %s interrupted (%s); recording it abandoned",
            mode, outcome.run_id, type(exc).__name__,
        )
        store.abandon_run(
            conn, outcome.run_id, f"abandoned: interrupted ({type(exc).__name__})"
        )
        raise


def _run_scan(
    conn: sqlite3.Connection,
    config: Config,
    outcome: ScanOutcome,
    *,
    mode: Mode,
    days: int | None,
    connector: MessageConnector | None,
    connectors: list[ConnectorBinding] | None,
    classifier: TracedClassifier | None,
    calendar_client: EventsCalendar | None,
    deliver: bool,
    progress: Progress | None,
) -> ScanOutcome:
    """The body of :func:`scan` once its run row is open."""
    stage2, calendar_client = _resolve_stage2(
        config, mode=mode, classifier=classifier,
        calendar_client=calendar_client, progress=progress,
    )
    successful_sources: set[str] = set()
    if mode == "live":
        live_bindings = _live_bindings(config, connector, connectors)
        try:
            successful_sources = _sync_or_offline(conn, config, live_bindings, outcome, progress)
        except ConnectorOffline as exc:
            return _abort_offline(conn, config, outcome, exc, progress)
        # Transcribe downloaded voice notes BEFORE analysis so a voice note is never
        # classified as its "[voice note]" placeholder and the cursor never skips
        # real content. No-op unless transcription is enabled; failures are
        # isolated per note and never block the analysis that follows. Dry-run skips
        # this — it replays stored messages with no network and no side effects.
        tr = run_transcription_phase(conn, config, progress=progress)
        outcome.transcriptions = tr.done
        _run_tripwire(conn, config, outcome, progress)
    elif mode == "dry_run":
        emit(progress, "• dry-run: replaying stored messages (no sync, no delivery)")
    else:
        emit(progress, "• process: analyzing monitored deltas since last cursor (no sync)")

    monitored = store.monitored_chats(conn)
    outcome.chats_monitored = len(monitored)
    for chat in monitored:
        ensure_source_funnel(
            outcome.source_funnels, str(chat["source"])
        ).monitored_channels += 1
    emit(progress, f"• monitoring {outcome.chats_monitored} chat(s)")

    for index, chat in enumerate(monitored):
        delta = _chat_delta(
            conn, config, int(chat["id"]),
            mode=mode, days=days, successful_sources=successful_sources,
        )
        if not delta:
            continue
        outcome.chats_with_delta += 1
        abort_error = _analyze_chat(
            conn, config, stage2, calendar_client, outcome, chat, delta,
            mode=mode, progress=progress,
        )
        if abort_error is not None:
            emit(progress, f"✗ aborted — Stage-2 classifier unreachable: {abort_error}")
            unanalysed = _unanalysed_after_abort(
                conn, config, outcome, chat, monitored[index + 1:],
                mode=mode, days=days, successful_sources=successful_sources,
            )
            return _finish_scan(
                conn, config, outcome, mode=mode, deliver=deliver, progress=progress,
                unanalysed=unanalysed, abort_error=abort_error,
            )

    return _finish_scan(conn, config, outcome, mode=mode, deliver=deliver, progress=progress)


def _release_chats_backup(config: Config, outcome: ScanOutcome, started: datetime) -> None:
    """Drop the first-compaction backup after a live scan that read the buffer cleanly."""
    whatsapp = outcome.source_funnels.get("whatsapp")
    if (
        outcome.mode == "live"
        and config.connector == "linked_device"
        and not (outcome.aborted or outcome.errors or outcome.source_errors)
        and whatsapp is not None
        and whatsapp.sync_status == sync_status_of(ok=True)
    ):
        release_compaction_backup(config.linked_device_dir, started)


def scan_outcome_to_dict(outcome: ScanOutcome) -> dict[str, Any]:
    """Serialize a :class:`ScanOutcome` to the structured result payload.

    This is the ``kind: "scan"``/``"process"`` result the Execution tab renders
    (the DB row's own ``kind`` column, set the same way in :func:`scan`): the
    full funnel, the would-be / sent Telegram text, and the per-chat error list.
    Used by the CLI to emit the run's result sentinel.
    """
    digest = outcome.digest
    return {
        "kind": "process" if outcome.mode == "process" else "scan",
        "ok": (
            run_delivery_ok(outcome.notification_status)
            and not outcome.aborted
            and not outcome.source_errors
        ),
        "run_id": outcome.run_id,
        "mode": outcome.mode,
        "funnel": {
            "chats_synced": outcome.chats_synced,
            "messages_synced": outcome.messages_synced,
            "chats_monitored": outcome.chats_monitored,
            "chats_with_delta": outcome.chats_with_delta,
            "transcriptions": outcome.transcriptions,
            "stage1_passed": outcome.stage1_passed,
            "stage2_llm_calls": outcome.stage2_llm_calls,
            "actionable": outcome.actionable,
            "tasks_exported": outcome.tasks_exported,
        },
        "notification_status": outcome.notification_status,
        "tripwire": {
            "scanned_messages": outcome.tripwire_scanned,
            "hits": outcome.tripwire_hits,
            "truncated": outcome.tripwire_truncated,
            "nudge_status": outcome.tripwire_nudge_status,
        },
        "telegram_text": digest.to_telegram_text() if digest and digest.has_actionable_items
        else None,
        "actionable_count": len(digest.items) if digest else 0,
        "errors": [{"chat_id": cid, "error": err} for cid, err in outcome.errors],
        "source_errors": [
            {"source": source, "error": error}
            for source, error in outcome.source_errors
        ],
        "sources": source_funnels_dict(outcome.source_funnels),
    }
