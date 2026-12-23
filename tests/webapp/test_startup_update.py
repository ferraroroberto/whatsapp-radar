"""The once-per-start update check runs from the app's own lifespan.

`src/self_restart.py` registers the check as a router startup handler, and an app with a
custom `lifespan` never fires those; `_lifespan` starts it, so a regression leaves
`/api/restart/startup-check` answering `not-started` for the life of the process. The git
work is faked: no test fetches or pulls the real checkout.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.webapp.server import STARTUP_UPDATE_ENV, create_app
from src.self_restart import StartupCheck
from src.web.webapp_config import WebappConfig

LOOPBACK = ("127.0.0.1", 5555)
ORIGIN = {"Origin": "http://testserver"}
FAKE_ANSWER: dict[str, Any] = {
    "state": "behind", "behind": 2, "ahead": 0, "checked_at": "2026-01-01T00:00:00Z",
}


@pytest.fixture
def runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The restart records and the auto-update setting live here, never in the real runtime data."""
    target = tmp_path / "runtime-data"
    monkeypatch.setenv("WHATSAPP_RADAR_DATA_DIR", str(target))
    return target


def _must_not_run(self: StartupCheck) -> dict[str, Any]:
    pytest.fail("the startup check ran when it should not have")


def _client() -> TestClient:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="t" * 32, auth_password="")
    return TestClient(app, client=LOOPBACK)


def _answer(client: TestClient) -> dict[str, Any]:
    """Read the check's answer, waiting while its background thread is still `checking`."""
    deadline = time.monotonic() + 5
    while True:
        body: dict[str, Any] = client.get("/api/restart/startup-check").json()
        if body["state"] != "checking" or time.monotonic() > deadline:
            return body
        time.sleep(0.02)


def test_the_lifespan_starts_the_check_and_serves_its_answer(
    runtime_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STARTUP_UPDATE_ENV, "on")
    monkeypatch.setattr(StartupCheck, "check", lambda self: dict(FAKE_ANSWER))
    with _client() as client:
        body = _answer(client)
    assert body["state"] == "behind"
    assert body["target"] == "app"


def test_without_the_lifespan_the_check_reads_not_started(
    runtime_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STARTUP_UPDATE_ENV, "on")
    monkeypatch.setattr(StartupCheck, "check", _must_not_run)
    res = _client().get("/api/restart/startup-check")
    assert res.json()["state"] == "not-started"


def test_the_off_switch_keeps_the_check_from_running(
    runtime_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(STARTUP_UPDATE_ENV, "off")
    monkeypatch.setattr(StartupCheck, "check", _must_not_run)
    with _client() as client:
        assert client.get("/api/restart/startup-check").json()["state"] == "not-started"


def test_auto_update_is_off_by_default_and_a_tap_keeps_it(runtime_dir: Path) -> None:
    client = _client()
    assert client.get("/api/restart/auto-update").json() == {"enabled": False}
    saved = client.post("/api/restart/auto-update", json={"enabled": True}, headers=ORIGIN)
    assert saved.status_code == 200
    assert client.get("/api/restart/auto-update").json() == {"enabled": True}
    assert (runtime_dir / "restart" / "settings.json").is_file()
