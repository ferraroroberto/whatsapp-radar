"""Execution router (/api/execution): request validation + argv composition.

These tests stub the spawn layer (``app.webapp.runs``) so they assert the
router's contract — which CLI argv each action composes, and the 400/403/409
gates — without launching a subprocess. The real spawn → poll → funnel path is
covered end-to-end in ``test_execution_runs.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.webapp import runs
from app.webapp.routers import execution as execution_router
from app.webapp.server import create_app
from src.config import Config, GmailConfig, GmailSender, HubConfig, TelegramConfig
from src.connector.factory import ConnectorBinding
from src.connector.gmail import GmailConnector
from src.web.webapp_config import WebappConfig

LOOPBACK = ("127.0.0.1", 5555)


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A loopback client whose spawn layer is stubbed; records the argv composed."""
    box: dict[str, Any] = {}

    def fake_start(kind: str, argv: list[str], *, env_overrides: dict[str, str] | None = None):
        box["kind"] = kind
        box["argv"] = argv
        box["env"] = env_overrides
        return {"kind": kind, "run_id": "20260101T000000"}

    monkeypatch.setattr(runs, "start_run", fake_start)
    monkeypatch.setattr(runs, "active_run", lambda: None)
    monkeypatch.setattr(runs, "list_runs", lambda limit=50: [])

    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    with TestClient(app, client=LOOPBACK) as client:
        box["client"] = client
        yield box


def _run(box: dict[str, Any], body: dict[str, Any]):
    return box["client"].post("/api/execution/run", json=body)


def test_scan_live_argv(captured: dict[str, Any]) -> None:
    res = _run(captured, {"action": "scan", "mode": "live"})
    assert res.status_code == 200
    assert captured["argv"] == ["scan"]
    assert captured["env"] and "WR_DB_PATH" in captured["env"]


def test_scan_dry_run_new_only_argv(captured: dict[str, Any]) -> None:
    _run(captured, {"action": "scan", "mode": "dry_run"})
    assert captured["argv"] == ["scan", "--dry-run"]


def test_scan_dry_run_days_argv(captured: dict[str, Any]) -> None:
    _run(captured, {"action": "scan", "mode": "dry_run", "days": 7})
    assert captured["argv"] == ["scan", "--dry-run", "--days", "7"]


def test_process_and_notify_and_resync_argv(captured: dict[str, Any]) -> None:
    _run(captured, {"action": "process", "mode": "dry_run"})
    assert captured["argv"] == ["review", "--dry-run"]
    _run(captured, {"action": "notify", "run": 5})
    assert captured["argv"] == ["notify", "--run", "5"]
    _run(captured, {"action": "resync"})
    assert captured["argv"] == ["resync"]


def test_reprocess_requires_confirm(captured: dict[str, Any]) -> None:
    blocked = _run(captured, {"action": "reprocess"})
    assert blocked.status_code == 403
    ok = _run(captured, {"action": "reprocess", "confirm": True})
    assert ok.status_code == 200
    assert captured["argv"] == ["reprocess", "--confirm"]


def test_bad_inputs_rejected(captured: dict[str, Any]) -> None:
    assert _run(captured, {}).status_code == 400  # missing action
    assert _run(captured, {"action": "bogus"}).status_code == 400
    assert _run(captured, {"action": "scan", "mode": "weird"}).status_code == 400
    assert _run(captured, {"action": "scan", "mode": "dry_run", "days": 0}).status_code == 400
    assert _run(captured, {"action": "notify", "run": -1}).status_code == 400


def test_busy_returns_409(captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def busy_start(*a: Any, **k: Any):
        raise runs.RunBusyError("a scan run (X) is still in progress")

    monkeypatch.setattr(runs, "start_run", busy_start)
    res = _run(captured, {"action": "resync"})
    assert res.status_code == 409


def test_kill_unknown_run_404(captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runs, "get_run", lambda *a, **k: None)
    res = captured["client"].post("/api/execution/runs/scan/nope/kill")
    assert res.status_code == 404


def test_syncs_endpoint_lists_recent_and_totals(tmp_path: Any) -> None:
    from app.webapp.server import create_app
    from src.db import store

    db = tmp_path / "syncs.sqlite3"
    conn = store.connect(db)
    store.record_sync(conn, source="resync", chats_added=2, chats_updated=1, messages_added=5)
    conn.close()

    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    app.state.db_path = db
    with TestClient(app, client=LOOPBACK) as client:
        body = client.get("/api/execution/syncs").json()

    assert body["syncs"][0]["source"] == "resync"
    assert body["syncs"][0]["messages_added"] == 5
    assert body["syncs"][0]["chats_added"] == 2
    assert set(body["totals"]) == {"chats", "messages", "by_source"}


def test_health_reports_connector_status(captured: dict[str, Any]) -> None:
    res = captured["client"].get("/api/execution/health")
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"name", "connected", "detail", "sources", "probed_age_s"}
    assert isinstance(body["connected"], bool)
    assert body["sources"][0]["source"] == "whatsapp"
    source = body["sources"][0]
    assert {"configured", "enabled", "authorized", "connected"} <= set(source)
    assert "token" not in str(source).lower()


def test_health_appends_calendar_source(captured: dict[str, Any]) -> None:
    """Sources health carries a read-only Calendar row after the message sources (#164)."""
    body = captured["client"].get("/api/execution/health").json()
    # Message source stays first; calendar is appended, never overall-health-bearing.
    assert body["sources"][0]["source"] == "whatsapp"
    calendar = [s for s in body["sources"] if s["source"] == "calendar"]
    assert len(calendar) == 1
    cal = calendar[0]
    assert {"token_present", "account_count", "accounts", "last_success_at"} <= set(cal)
    assert isinstance(cal["account_count"], int)
    assert "refresh_token" not in str(cal).lower()


def test_health_shows_safe_gmail_account_whitelist_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "token.json"
    token.write_text('{"refresh_token":"must-never-return"}', encoding="utf-8")
    gmail = GmailConfig(
        token_path=token,
        senders=(GmailSender("updates@example.test", "School Updates"),),
    )
    cfg = Config(
        db_path=tmp_path / "health.sqlite3",
        connector="fixture",
        classifier="stub",
        hub=HubConfig("http://127.0.0.1:8000", "stub"),
        notifier="none",
        telegram=TelegramConfig("", ""),
        linked_device_dir=tmp_path / "buffer",
        sources=("gmail",),
        gmail=gmail,
    )

    class FakeClient:
        def get_profile(self) -> dict[str, Any]:
            return {"emailAddress": "family@example.test", "messagesTotal": 20}

        def list_labels(self) -> list[dict[str, Any]]:
            return []

        def list_message_ids(self, *, query: str, label_ids: list[str] | None = None) -> list[str]:
            return []

        def get_message(self, message_id: str, *, metadata_only: bool = False) -> dict[str, Any]:
            return {}

        def close(self) -> None:
            return None

    connector = GmailConnector(gmail, client=FakeClient())
    monkeypatch.setattr(execution_router, "load_config", lambda: cfg)
    monkeypatch.setattr(
        execution_router,
        "build_connectors",
        lambda _cfg: [ConnectorBinding("gmail", connector)],
    )
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    app.state.db_path = cfg.db_path
    with TestClient(app, client=LOOPBACK) as client:
        source = client.get("/api/execution/health").json()["sources"][0]

    assert source["account"] == "f***@example.test"
    assert source["configured"] is True
    assert source["authorized"] is True
    assert source["whitelist_valid"] is True
    assert source["whitelist"]["senders"] == [
        {"address": "updates@example.test", "name": "School Updates"}
    ]
    assert "must-never-return" not in str(source)
    assert str(token) not in str(source)


def test_health_probe_does_not_block_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#393: a slow connector probe must not freeze ``/healthz`` or other requests.

    The probe blocks on an event that a timer releases after ``HOLD_S``. If the
    route runs on the event-loop thread, ``/healthz`` queues behind it and takes
    about that long; threaded, it answers immediately.
    """
    import threading
    import time

    from src.connector.base import ConnectorStatus

    hold_s = 3.0
    probing = threading.Event()
    release = threading.Event()

    class SlowConnector:
        def connect(self) -> ConnectorStatus:
            probing.set()
            release.wait(timeout=10)
            return ConnectorStatus("slow-fake", True, "ok")

        def status(self) -> ConnectorStatus:
            return ConnectorStatus("slow-fake", False, "unknown")

        def stop(self) -> None:
            return None

    cfg = Config(
        db_path=tmp_path / "slow.sqlite3",
        connector="fixture",
        classifier="stub",
        hub=HubConfig("http://127.0.0.1:8000", "stub"),
        notifier="none",
        telegram=TelegramConfig("", ""),
        linked_device_dir=tmp_path / "buffer",
    )
    monkeypatch.setattr(execution_router, "load_config", lambda: cfg)
    monkeypatch.setattr(
        execution_router,
        "build_connectors",
        lambda _cfg: [ConnectorBinding("whatsapp", SlowConnector())],  # type: ignore[arg-type]
    )
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")
    app.state.db_path = cfg.db_path

    health: dict[str, Any] = {}
    with TestClient(app, client=LOOPBACK) as client:
        worker = threading.Thread(
            target=lambda: health.update(res=client.get("/api/execution/health"))
        )
        worker.start()
        assert probing.wait(timeout=5), "the slow probe never started"
        timer = threading.Timer(hold_s, release.set)
        timer.start()
        try:
            started = time.monotonic()
            healthz = client.get("/healthz")
            elapsed = time.monotonic() - started
        finally:
            worker.join(timeout=15)
            timer.cancel()
            release.set()

    assert healthz.status_code == 200
    assert elapsed < hold_s / 2, f"/healthz waited {elapsed:.1f}s behind the slow probe"
    assert health["res"].status_code == 200
