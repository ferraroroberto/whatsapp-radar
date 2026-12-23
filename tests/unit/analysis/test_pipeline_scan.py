"""Unified scan pipeline: live funnel, dry-run replay, and the audit trace.

All offline: the fixture connector, the deterministic stub, and fake classifiers
stand in for any network. No WhatsApp credentials, no hub, no Telegram.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.analysis.classify.classifier import (
    ClassificationOutcome,
    ClassifierUnavailable,
    StubClassifier,
)
from src.analysis.scanning.pipeline import scan, scan_outcome_to_dict
from src.config import Config, FamilyConfig, HubConfig, TelegramConfig, TripwireConfig
from src.connector.fixture import FixtureConnector
from src.db import store
from src.models import ChatRecord, MessageRecord, StoredMessage
from src.notify import telegram as telegram_mod
from tests.helpers import OfflineConnector, chat_id_by_source, insert_message

_ACTIONABLE_JSON = json.dumps(
    {
        "action_required": True,
        "priority": "high",
        "summary": "Pay the fee",
        "suggested_next_action": "Pay it",
        "deadline": "today",
        "confidence": 0.9,
        "evidence_message_ids": ["x"],
    }
)


def _config(tmp_path: Path, *, notifier: str = "none") -> Config:
    return Config(
        db_path=tmp_path / "unused.sqlite3",
        connector="fixture",
        classifier="stub",
        hub=HubConfig(base_url="http://127.0.0.1:8000", model="claude_sonnet"),
        notifier=notifier,
        telegram=TelegramConfig(bot_token="t", chat_id="c"),
        linked_device_dir=tmp_path / "ld",
    )


def _config_with_reminders(tmp_path: Path) -> Config:
    return replace(
        _config(tmp_path),
        family=FamilyConfig(reminder_calendar_id="family@example.test", reminder_time="07:30"),
    )


class _FakeWriteClient:
    """A fake Calendar events client — records insert calls, never touches Google."""

    def __init__(self) -> None:
        self.insert_calls: list[dict[str, Any]] = []

    def insert_event(self, *, calendar_id: str, event: dict[str, Any]) -> dict[str, Any]:
        self.insert_calls.append({"calendar_id": calendar_id, "event": event})
        return {"id": f"evt-{len(self.insert_calls)}", **event}

    def delete_event(self, *, calendar_id: str, event_id: str) -> None:
        raise AssertionError("not exercised in these tests")

    def close(self) -> None:
        return None


def _monitor(conn: sqlite3.Connection, source_chat_id: str) -> int:
    chat_id = chat_id_by_source(conn, source_chat_id)
    store.set_chat_status(conn, chat_id, "monitored")
    return chat_id


def _trace(conn: sqlite3.Connection, run_id: int, chat_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM analysis_trace WHERE run_id = ? AND chat_id = ?", (run_id, chat_id)
    ).fetchone()
    assert row is not None
    return row


class _FakeTraced:
    """A Stage-2 classifier that records calls and returns canned trace metadata."""

    def __init__(self, raw_output: str, *, stop_reason: str | None = None) -> None:
        self.calls = 0
        self._raw = raw_output
        self._stop_reason = stop_reason

    def classify_traced(
        self,
        chat_display_name: str,
        delta: list[StoredMessage],
        prior_context: str | None,
        *,
        source: str = "whatsapp",
    ) -> ClassificationOutcome:
        self.calls += 1
        return ClassificationOutcome(
            raw_output=self._raw,
            llm_called=True,
            system_prompt="SYSTEM-PROMPT",
            user_prompt=f"USER-PROMPT for {chat_display_name}",
            raw_response=f"<think>reasoning</think>{self._raw}",
            stop_reason=self._stop_reason,
        )


# --- offline preflight gate (#29) -----------------------------------------

def test_live_scan_aborts_offline_without_syncing_or_advancing(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    chat_id = _monitor(ingested_conn, "chat-class-4a")

    outcome = scan(
        ingested_conn,
        _config(tmp_path),  # connector="fixture" → no relaunch attempt, just abort
        mode="live",
        connector=OfflineConnector(),
        classifier=StubClassifier(),
    )

    # Aborted loudly: not a clean completed run, and surfaced as not-ok.
    assert outcome.notification_status == "offline"
    assert outcome.chats_synced == 0
    assert outcome.errors and "offline" in outcome.errors[0][1]
    assert scan_outcome_to_dict(outcome)["ok"] is False

    # The run is recorded as failed (a scheduled job sees red, not green).
    row = ingested_conn.execute(
        "SELECT status, notification_status FROM review_runs WHERE id = ?", (outcome.run_id,)
    ).fetchone()
    assert row["status"] == "failed"
    assert row["notification_status"] == "offline"

    # Read-only guarantee held: no cursor advanced, nothing delivered.
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone() is None
    assert ingested_conn.execute(
        "SELECT COUNT(*) AS n FROM notifications WHERE run_id = ?", (outcome.run_id,)
    ).fetchone()["n"] == 0


# --- live funnel -----------------------------------------------------------

def test_live_scan_syncs_analyzes_monitored_and_records_funnel(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _monitor(ingested_conn, "chat-class-4a")
    _monitor(ingested_conn, "chat-school-parents")  # building left unmonitored

    outcome = scan(
        ingested_conn,
        _config(tmp_path),
        mode="live",
        connector=FixtureConnector(),
        classifier=StubClassifier(),
    )

    assert outcome.chats_synced == 3  # all chats synced, monitored and not
    assert outcome.chats_monitored == 2
    assert outcome.chats_with_delta == 2
    assert outcome.stage1_passed == 2
    assert outcome.actionable == 2
    assert outcome.notification_status == "skipped"  # notifier is 'none'
    assert outcome.digest is not None and outcome.digest.has_actionable_items

    # The funnel is persisted on the run row, not just returned.
    row = ingested_conn.execute(
        "SELECT mode, chats_synced, chats_monitored, stage1_passed, actionable, "
        "notification_status FROM review_runs WHERE id = ?",
        (outcome.run_id,),
    ).fetchone()
    assert row["mode"] == "live"
    assert (row["chats_synced"], row["chats_monitored"]) == (3, 2)
    assert (row["stage1_passed"], row["actionable"]) == (2, 2)
    assert row["notification_status"] == "skipped"


def test_live_scan_delivers_when_configured(
    ingested_conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: dict[str, Any] = {}

    def fake_urlopen(request: Any, timeout: int = 0):  # noqa: ANN401
        sent["body"] = json.loads(request.data.decode("utf-8"))

        class _Resp:
            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

        class _Ctx:
            def __enter__(self) -> _Resp:
                return _Resp()

            def __exit__(self, *exc: object) -> None:
                return None

        return _Ctx()

    monkeypatch.setattr(telegram_mod.urllib.request, "urlopen", fake_urlopen)
    _monitor(ingested_conn, "chat-class-4a")

    outcome = scan(
        ingested_conn,
        _config(tmp_path, notifier="telegram"),
        mode="live",
        connector=FixtureConnector(),
        classifier=StubClassifier(),
    )

    assert outcome.notification_status == "sent"
    assert "Class 4A Group" in sent["body"]["text"]


def test_live_scan_advances_cursor_so_second_run_is_noop(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _monitor(ingested_conn, "chat-class-4a")
    config = _config(tmp_path)

    first = scan(
        ingested_conn, config, mode="live",
        connector=FixtureConnector(), classifier=StubClassifier(),
    )
    assert first.chats_with_delta == 1

    second = scan(
        ingested_conn, config, mode="live",
        connector=FixtureConnector(), classifier=StubClassifier(),
    )
    assert second.chats_with_delta == 0  # cursor advanced after the first run


# --- dry run ---------------------------------------------------------------

def test_dry_run_replays_without_cursor_or_delivery(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    chat_id = _monitor(ingested_conn, "chat-class-4a")

    outcome = scan(ingested_conn, _config(tmp_path), mode="dry_run", classifier=StubClassifier())

    assert outcome.chats_with_delta == 1
    assert outcome.actionable == 1
    assert outcome.notification_status == "dry_run"
    assert outcome.digest is not None and outcome.digest.has_actionable_items

    # No cursor advanced.
    state = ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    assert state is None

    # Nothing delivered.
    notifs = ingested_conn.execute(
        "SELECT COUNT(*) AS n FROM notifications WHERE run_id = ?", (outcome.run_id,)
    ).fetchone()["n"]
    assert notifs == 0

    # A full trace was still recorded.
    assert _trace(ingested_conn, outcome.run_id, chat_id)["final_action"] == "actionable"


def test_dry_run_is_deterministic(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _monitor(ingested_conn, "chat-class-4a")
    _monitor(ingested_conn, "chat-school-parents")
    config = _config(tmp_path)

    first = scan(ingested_conn, config, mode="dry_run", classifier=StubClassifier())
    second = scan(ingested_conn, config, mode="dry_run", classifier=StubClassifier())

    assert first.digest is not None and second.digest is not None
    assert first.chats_with_delta == second.chats_with_delta
    assert first.actionable == second.actionable
    assert [i.chat for i in first.digest.items] == [i.chat for i in second.digest.items]


def test_dry_run_days_windows_the_replay(conn: sqlite3.Connection, tmp_path: Path) -> None:
    chat_id = store.upsert_chat(conn, ChatRecord(source_chat_id="c-win", display_name="Window"))
    store.set_chat_status(conn, chat_id, "monitored")
    now = datetime.now(UTC)
    insert_message(
        conn, chat_id,
        MessageRecord(
            source_message_id="old",
            message_timestamp=(now - timedelta(days=10)).isoformat(),
            text="hello",
        ),
    )
    insert_message(
        conn, chat_id,
        MessageRecord(
            source_message_id="recent",
            message_timestamp=(now - timedelta(hours=2)).isoformat(),
            text="hello",
        ),
    )

    outcome = scan(conn, _config(tmp_path), mode="dry_run", days=1, classifier=StubClassifier())

    ids = json.loads(_trace(conn, outcome.run_id, chat_id)["input_message_ids_json"])
    assert ids == ["recent"]  # the 10-day-old message is outside the window


# --- audit trace -----------------------------------------------------------

def test_trace_captures_prompt_and_raw_response(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    fake = _FakeTraced(_ACTIONABLE_JSON)

    outcome = scan(
        ingested_conn, _config(tmp_path), mode="live",
        connector=FixtureConnector(), classifier=fake,
    )

    assert fake.calls == 1
    assert outcome.stage2_llm_calls == 1
    row = _trace(ingested_conn, outcome.run_id, chat_id)
    assert row["stage1_passed"] == 1
    assert json.loads(row["stage1_roots_json"])  # Stage-1 evidence recorded
    assert row["llm_system_prompt"] == "SYSTEM-PROMPT"
    assert row["llm_user_prompt"].startswith("USER-PROMPT for Class 4A Group")
    assert "<think>" in row["llm_raw_response"]
    assert row["final_action"] == "actionable"
    assert json.loads(row["parsed_result_json"])["action_required"] is True
    assert "Class 4A Group" in row["telegram_text"]
    # Per-message audit record (#12): one entry per analyzed message, each
    # carrying the Stage-1 roots it matched. At least one message in an
    # actionable chat must have matched a root (that's why it passed Stage 1).
    messages = json.loads(row["messages_json"])
    assert messages and all({"id", "sender", "text", "roots"} <= m.keys() for m in messages)
    assert any(m["roots"] for m in messages)


def test_resolved_deadline_date_round_trips_to_digest(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # A model that resolves a relative date to an absolute one (#71): the
    # deadline_date must persist on the analysis item and reach the digest item,
    # so the human sees an absolute date, not a relative word.
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    resolved = json.dumps(
        {
            "action_required": True,
            "priority": "high",
            "summary": "Bring long trousers — was 'tomorrow' on Jun 8, that is today",
            "suggested_next_action": "Pack them now",
            "deadline": "tomorrow",
            "deadline_date": "2026-06-09",
            "confidence": 0.95,
            "evidence_message_ids": ["c4a-0002"],
        }
    )

    outcome = scan(
        ingested_conn, _config(tmp_path), mode="live",
        connector=FixtureConnector(), classifier=_FakeTraced(resolved),
    )

    assert outcome.digest is not None
    item = next(i for i in outcome.digest.items if i.chat == "Class 4A Group")
    assert item.deadline_date == "2026-06-09"
    # Persisted on the row, not just carried in memory.
    row = ingested_conn.execute(
        "SELECT deadline_date FROM analysis_items WHERE run_id = ? AND chat_id = ?",
        (outcome.run_id, chat_id),
    ).fetchone()
    assert row["deadline_date"] == "2026-06-09"


def _routine_json(**overrides: Any) -> str:
    payload = {
        "action_required": True,
        "priority": "high",
        "summary": "Bring the permission slip",
        "suggested_next_action": "Sign and return it",
        "deadline": "Friday",
        "deadline_date": "2026-06-12",
        "confidence": 0.95,
        "evidence_message_ids": ["c4a-0002"],
        "child": "Sam",
        "task_category": "permission_slip",
        "prep_complexity": "routine",
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_routine_item_creates_one_calendar_event(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """A routine item with a resolved child + deadline creates one reminder (#218)."""
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    write_client = _FakeWriteClient()

    outcome = scan(
        ingested_conn, _config_with_reminders(tmp_path), mode="live",
        connector=FixtureConnector(), classifier=_FakeTraced(_routine_json()),
        calendar_client=write_client,
    )

    assert len(write_client.insert_calls) == 1
    assert write_client.insert_calls[0]["calendar_id"] == "family@example.test"
    row = ingested_conn.execute(
        "SELECT calendar_event_id FROM analysis_items WHERE run_id = ? AND chat_id = ?",
        (outcome.run_id, chat_id),
    ).fetchone()
    assert row["calendar_event_id"] == "evt-1"
    # Additive only — the existing Telegram digest text is unaffected.
    assert outcome.digest is not None
    item = next(i for i in outcome.digest.items if i.chat == "Class 4A Group")
    assert item.summary == "Bring the permission slip"


def test_non_routine_item_creates_no_calendar_event(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _monitor(ingested_conn, "chat-class-4a")
    write_client = _FakeWriteClient()

    scan(
        ingested_conn, _config_with_reminders(tmp_path), mode="live",
        connector=FixtureConnector(),
        classifier=_FakeTraced(_routine_json(prep_complexity="non_routine")),
        calendar_client=write_client,
    )

    assert write_client.insert_calls == []


def test_missing_child_or_deadline_falls_back_gracefully(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """No child/deadline resolved -> Telegram-only, exactly like before #218."""
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    write_client = _FakeWriteClient()

    outcome = scan(
        ingested_conn, _config_with_reminders(tmp_path), mode="live",
        connector=FixtureConnector(),
        classifier=_FakeTraced(_routine_json(child=None, deadline_date=None)),
        calendar_client=write_client,
    )

    assert write_client.insert_calls == []
    row = ingested_conn.execute(
        "SELECT calendar_event_id FROM analysis_items WHERE run_id = ? AND chat_id = ?",
        (outcome.run_id, chat_id),
    ).fetchone()
    assert row["calendar_event_id"] is None
    assert outcome.digest is not None
    assert any(i.chat == "Class 4A Group" for i in outcome.digest.items)  # still alerted


def test_calendar_reminders_stay_off_without_configured_calendar(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """An injected client is still gated on `family.reminder_calendar_id` (#218)."""
    _monitor(ingested_conn, "chat-class-4a")
    write_client = _FakeWriteClient()

    scan(
        ingested_conn, _config(tmp_path), mode="live",  # default: reminder_calendar_id=""
        connector=FixtureConnector(), classifier=_FakeTraced(_routine_json()),
        calendar_client=write_client,
    )

    assert write_client.insert_calls == []


def test_calendar_reminders_never_fire_in_dry_run(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """Dry-run replays the same messages every call — must never mint an event."""
    _monitor(ingested_conn, "chat-class-4a")
    write_client = _FakeWriteClient()

    scan(
        ingested_conn, _config_with_reminders(tmp_path), mode="dry_run",
        classifier=_FakeTraced(_routine_json()), calendar_client=write_client,
    )

    assert write_client.insert_calls == []


def test_stage1_noise_skips_the_llm(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    chat_id = _monitor(ingested_conn, "chat-building")  # only small talk, no roots
    fake = _FakeTraced(_ACTIONABLE_JSON)

    outcome = scan(
        ingested_conn, _config(tmp_path), mode="live",
        connector=FixtureConnector(), classifier=fake,
    )

    assert fake.calls == 0  # Stage 1 gated the LLM
    assert outcome.stage1_passed == 0
    assert outcome.stage2_llm_calls == 0
    row = _trace(ingested_conn, outcome.run_id, chat_id)
    assert row["final_action"] == "not_actionable"
    assert row["llm_called"] == 0
    # The filtered messages are still recorded per-message, each with no roots —
    # so the operator can see exactly what went through and why it didn't trigger.
    messages = json.loads(row["messages_json"])
    assert messages and all(m["roots"] == [] for m in messages)
    # Cursor still advances: the delta was processed (just not actionable).
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone() is not None


def test_discovered_tripwire_hits_never_reach_stage2(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _monitor(ingested_conn, "chat-building")  # monitored, but only small talk
    now = datetime.now(UTC).isoformat(timespec="seconds")
    insert_message(
        ingested_conn,
        chat_id_by_source(ingested_conn, "chat-class-4a"),
        MessageRecord("tripwire-recent", now, "Urgent payment deadline", "Teacher"),
    )
    fake = _FakeTraced(_ACTIONABLE_JSON)

    outcome = scan(
        ingested_conn,
        _config(tmp_path),
        mode="live",
        connector=FixtureConnector(),
        classifier=fake,
    )

    assert outcome.tripwire_hits >= 1
    assert fake.calls == 0
    assert outcome.stage2_llm_calls == 0
    assert scan_outcome_to_dict(outcome)["tripwire"]["hits"] >= 1


def test_tripwire_weekly_nudge_is_opt_in_and_cadenced(
    ingested_conn: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    alerts: list[str] = []

    def fake_alert(
        _config: Config, text: str, *, run_id: int | None = None
    ) -> tuple[str, None]:
        alerts.append(text)
        return "sent", None

    monkeypatch.setattr("src.analysis.scanning.pipeline.send_alert", fake_alert)
    base = _config(tmp_path)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    insert_message(
        ingested_conn,
        chat_id_by_source(ingested_conn, "chat-class-4a"),
        MessageRecord("tripwire-nudge", now, "Urgent payment deadline", "Teacher"),
    )

    scan(
        ingested_conn,
        base,
        mode="live",
        connector=FixtureConnector(),
        classifier=StubClassifier(),
    )
    assert alerts == []

    enabled = replace(
        base,
        tripwire=TripwireConfig(telegram_nudge_enabled=True, nudge_cadence_days=7),
    )
    scan(
        ingested_conn,
        enabled,
        mode="live",
        connector=FixtureConnector(),
        classifier=StubClassifier(),
    )
    scan(
        ingested_conn,
        enabled,
        mode="live",
        connector=FixtureConnector(),
        classifier=StubClassifier(),
    )

    assert len(alerts) == 1
    assert "unmonitored" in alerts[0].lower()
    assert "Class 4A Group" in alerts[0]


def test_contract_error_traces_and_does_not_advance_cursor(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    config = _config(tmp_path)

    bad = scan(
        ingested_conn, config, mode="live",
        connector=FixtureConnector(), classifier=_FakeTraced("{ not valid json"),
    )

    assert bad.errors and bad.errors[0][0] == chat_id
    row = _trace(ingested_conn, bad.run_id, chat_id)
    assert row["final_action"] == "contract_error"
    assert row["parsed_result_json"] is None
    assert row["error"]
    # No analysis item, no cursor advance -> the same delta is retried next run.
    assert ingested_conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_items WHERE run_id = ?", (bad.run_id,)
    ).fetchone()["n"] == 0
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone() is None

    recovered = scan(
        ingested_conn, config, mode="live",
        connector=FixtureConnector(), classifier=StubClassifier(),
    )
    assert recovered.chats_with_delta == 1
    assert recovered.actionable == 1


def test_truncated_response_is_distinct_from_contract_error(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # A reasoning model that spends its whole budget on <think> and never reaches
    # the JSON (stop_reason == 'max_tokens') must be recorded as a distinct,
    # self-explanatory state — not the generic contract_error a malformed-but-
    # complete response would get.
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    config = _config(tmp_path)
    truncated = _FakeTraced("<think>endless reasoning that never closes", stop_reason="max_tokens")

    bad = scan(
        ingested_conn, config, mode="live",
        connector=FixtureConnector(), classifier=truncated,
    )

    assert bad.errors and bad.errors[0][0] == chat_id
    assert "max_tokens" in bad.errors[0][1]
    row = _trace(ingested_conn, bad.run_id, chat_id)
    assert row["final_action"] == "llm_truncated"
    assert row["parsed_result_json"] is None
    assert "max_tokens" in row["error"]
    # Same safety as a contract error: no analysis item, no cursor advance.
    assert ingested_conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_items WHERE run_id = ?", (bad.run_id,)
    ).fetchone()["n"] == 0
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone() is None


# --- Stage-2 classifier unreachable (#298) ---------------------------------

class _UnavailableTraced:
    """A Stage-2 classifier standing in for a hub that is down or timing out."""

    def __init__(self) -> None:
        self.calls = 0

    def classify_traced(
        self,
        chat_display_name: str,
        delta: list[StoredMessage],
        prior_context: str | None,
        *,
        source: str = "whatsapp",
    ) -> ClassificationOutcome:
        self.calls += 1
        raise ClassifierUnavailable("hub unreachable at http://127.0.0.1:8000: boom")


def test_live_scan_aborts_when_classifier_is_unreachable(
    ingested_conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_id = _monitor(ingested_conn, "chat-class-4a")
    _monitor(ingested_conn, "chat-school-parents")
    alerts: list[str] = []

    def fake_alert(_config: Config, text: str) -> tuple[str, None]:
        alerts.append(text)
        return "sent", None

    # The abort path is shared with `wr review`, so it alerts through review.py.
    monkeypatch.setattr("src.analysis.scanning.review.send_alert", fake_alert)
    stage2 = _UnavailableTraced()

    outcome = scan(
        ingested_conn,
        _config(tmp_path),
        mode="live",
        connector=FixtureConnector(),
        classifier=stage2,
    )

    # Stopped once, not once per monitored chat: a dead hub fails identically
    # for every remaining chat.
    assert stage2.calls == 1
    assert outcome.notification_status == "classifier_offline"
    assert outcome.errors and "unreachable" in outcome.errors[0][1]
    assert scan_outcome_to_dict(outcome)["ok"] is False
    assert alerts and "classifier unreachable" in alerts[0].lower()

    # The run row is finalized as failed — never left stranded at 'running'.
    row = ingested_conn.execute(
        "SELECT status, notification_status, chats_synced FROM review_runs WHERE id = ?",
        (outcome.run_id,),
    ).fetchone()
    assert row["status"] == "failed"
    assert row["notification_status"] == "classifier_offline"
    assert row["chats_synced"] == 3  # the sync that did happen is still recorded

    # Nothing was analysed, so no cursor moved: the delta is retried next run.
    assert ingested_conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_items WHERE run_id = ?", (outcome.run_id,)
    ).fetchone()["n"] == 0
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_id,)
    ).fetchone() is None


class _HubDiesAfterFirstChat:
    """Classifies one chat as actionable, then the hub becomes unreachable."""

    def __init__(self, healthy_chat: str) -> None:
        self._healthy_chat = healthy_chat
        self.seen: list[str] = []

    def classify_traced(
        self,
        chat_display_name: str,
        delta: list[StoredMessage],
        prior_context: str | None,
        *,
        source: str = "whatsapp",
    ) -> ClassificationOutcome:
        self.seen.append(chat_display_name)
        if chat_display_name != self._healthy_chat:
            raise ClassifierUnavailable("hub unreachable at http://127.0.0.1:8000: boom")
        return ClassificationOutcome(
            raw_output=_ACTIONABLE_JSON,
            llm_called=True,
            system_prompt="SYSTEM-PROMPT",
            user_prompt="USER-PROMPT",
            raw_response=_ACTIONABLE_JSON,
            stop_reason=None,
        )


def test_classifier_abort_still_delivers_alerts_saved_before_it(
    ingested_conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat A actionable, hub gone before chat B: A's alert is sent, the run is aborted."""
    chat_a = _monitor(ingested_conn, "chat-class-4a")
    chat_b = _monitor(ingested_conn, "chat-school-parents")
    delivered: list[str] = []
    alerts: list[str] = []

    def fake_deliver(_conn: sqlite3.Connection, _config: Config, _run_id: int, digest: Any):
        delivered.append(digest.to_telegram_text())
        return "sent", None

    def fake_alert(_config: Config, text: str) -> tuple[str, None]:
        alerts.append(text)
        return "sent", None

    monkeypatch.setattr("src.analysis.scanning.pipeline.deliver_digest", fake_deliver)
    monkeypatch.setattr("src.analysis.scanning.review.send_alert", fake_alert)
    stage2 = _HubDiesAfterFirstChat("Class 4A Group")

    outcome = scan(
        ingested_conn,
        _config(tmp_path),
        mode="live",
        connector=FixtureConnector(),
        classifier=stage2,
    )

    assert stage2.seen == ["Class 4A Group", "School Parents Group"]
    assert len(delivered) == 1 and "Pay the fee" in delivered[0]
    assert outcome.aborted is True
    assert outcome.notification_status == "sent"
    assert scan_outcome_to_dict(outcome)["ok"] is False
    row = ingested_conn.execute(
        "SELECT status, notification_status, chats_reviewed FROM review_runs WHERE id = ?",
        (outcome.run_id,),
    ).fetchone()
    assert row["status"] == "failed"
    assert row["notification_status"] == "sent"
    assert row["chats_reviewed"] == 2

    # Only B was left unanalysed — A was done, so the abort alert must not name it.
    assert len(alerts) == 1
    assert "School Parents Group" in alerts[0]
    assert "Class 4A Group" not in alerts[0]
    assert "1 chat(s)" in alerts[0]

    # A's cursor advanced; B's is held for the next run.
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_a,)
    ).fetchone() is not None
    assert ingested_conn.execute(
        "SELECT 1 FROM chat_review_state WHERE chat_id = ?", (chat_b,)
    ).fetchone() is None


def test_audit_trace_text_matches_delivered_digest_for_non_routine_item(
    ingested_conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """The run trace's `telegram_text` must carry the same follow-up line the digest does (#348)."""
    chat_id = _monitor(ingested_conn, "chat-class-4a")

    outcome = scan(
        ingested_conn, _config(tmp_path), mode="live",
        connector=FixtureConnector(),
        classifier=_FakeTraced(_routine_json(prep_complexity="non_routine")),
    )

    row = _trace(ingested_conn, outcome.run_id, chat_id)
    assert outcome.digest is not None
    assert "Needs your own follow-up" in outcome.digest.to_telegram_text()
    assert "Needs your own follow-up" in row["telegram_text"]
