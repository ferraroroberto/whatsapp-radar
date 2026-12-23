"""This app's three Google grants: declarations, builders, Settings route and consent.

Offline. Every token is an invented file under ``tmp_path`` and every Google call
goes to a fake, so nothing here reads a real token or reaches Google.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.webapp.server import create_app
from scripts import google_consent
from src.config import load_config
from src.google_access import (
    APP_NAME,
    GRANT_IDS,
    build_events_calendar,
    google_connections,
)
from src.google_oauth import (
    CALENDAR_EVENTS,
    CALENDAR_READONLY,
    GMAIL_READONLY,
    ConsentError,
    MissingScopeError,
    load_credentials,
)
from src.web.webapp_config import WebappConfig

SECRET = "never-show-this"
LOOPBACK = ("127.0.0.1", 50000)
_TOKEN_ENV = {
    "gmail": "WR_GMAIL_TOKEN_PATH",
    "calendar": "WR_CALENDAR_TOKEN_PATH",
    "calendar-write": "WR_CALENDAR_WRITE_TOKEN_PATH",
}


@pytest.fixture
def token_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Point each grant's configured token at a file under ``tmp_path`` (absent so far)."""
    paths = {grant: tmp_path / f"{grant}-token.json" for grant in _TOKEN_ENV}
    for grant, variable in _TOKEN_ENV.items():
        monkeypatch.setenv(variable, str(paths[grant]))
    return paths


def _write_token(path: Path, scope: str) -> None:
    path.write_text(json.dumps({"refresh_token": SECRET, "scopes": [scope]}), encoding="utf-8")


def test_each_grant_has_its_own_token_and_one_narrow_scope(
    token_paths: dict[str, Path],
) -> None:
    connections = google_connections(load_config())

    assert [(c.id, c.token_path, c.scopes) for c in connections] == [
        ("gmail", token_paths["gmail"], (GMAIL_READONLY,)),
        ("calendar", token_paths["calendar"], (CALENDAR_READONLY,)),
        ("calendar-write", token_paths["calendar-write"], (CALENDAR_EVENTS,)),
    ]
    assert tuple(c.id for c in connections) == GRANT_IDS
    for connection in connections:
        # Shown on screen: no machine path, and it names the grant it renews.
        assert connection.consent_command.endswith(f"-m scripts.google_consent {connection.id}")
        assert str(connection.token_path) not in connection.consent_command


class _Credentials:
    valid = True
    refresh_token = SECRET


class _Events:
    def __init__(self) -> None:
        self.inserted: list[dict[str, Any]] = []

    def events(self) -> _Events:
        return self

    def insert(self, *, calendarId: str, body: dict[str, Any]) -> _Events:
        self.inserted.append(body)
        return self

    def execute(self) -> dict[str, Any]:
        return {"id": "new-1"}


def test_the_events_client_uses_the_events_token_and_marks_what_it_creates(
    token_paths: dict[str, Path], tmp_path: Path
) -> None:
    _write_token(token_paths["calendar-write"], CALENDAR_EVENTS)
    service = _Events()
    loaded: list[list[str]] = []

    def loader(_data: dict[str, Any], scopes: list[str]) -> _Credentials:
        loaded.append(scopes)
        return _Credentials()

    client = build_events_calendar(
        load_config().calendar,
        backup_root=tmp_path / "backups",
        credential_loader=loader,
        request_factory=lambda: None,
        service_builder=lambda *_args: service,
    )
    client.insert_event(calendar_id="someone@example.test", event={"summary": "x"})

    assert loaded == [[CALENDAR_EVENTS]]
    private = service.inserted[0]["extendedProperties"]["private"]
    assert private == {"fleet_event": "1", "fleet_app": APP_NAME}
    # The app's own use is noted beside its own token.
    assert (tmp_path / "calendar-write-token.json.last-use.json").is_file()


def test_the_events_client_refuses_a_read_only_token(token_paths: dict[str, Path]) -> None:
    _write_token(token_paths["calendar-write"], CALENDAR_READONLY)

    with pytest.raises(MissingScopeError):
        build_events_calendar(load_config().calendar)


def test_settings_reads_each_grant_honestly_and_sends_no_token(
    token_paths: dict[str, Path],
) -> None:
    # Gmail: no file. Calendar: a file that is not a token. Events: wrong scope.
    token_paths["calendar"].write_text("not json " + SECRET, encoding="utf-8")
    _write_token(token_paths["calendar-write"], CALENDAR_READONLY)
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="")

    with TestClient(app, client=LOOPBACK) as client:
        response = client.get("/api/google/connection")

    states = {item["id"]: item["state"] for item in response.json()["connections"]}
    assert states == {"gmail": "missing", "calendar": "unknown", "calendar-write": "missing"}
    assert SECRET not in response.text
    assert "token.json" not in response.text


def test_settings_route_refuses_a_caller_without_the_token(
    token_paths: dict[str, Path],
) -> None:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="expected-token")

    with TestClient(app, client=("100.64.0.9", 50000)) as client:
        assert client.get("/api/google/connection").status_code == 401


def test_a_token_saved_by_google_auth_itself_still_loads(tmp_path: Path) -> None:
    """The existing token files are google-auth's own ``to_json`` and keep working.

    They name the client that minted them, so nothing about the shared client
    file is needed to use one: a grant works until a new consent replaces it.
    """
    from google.oauth2.credentials import Credentials

    saved = Credentials(
        token="invented-access",
        refresh_token=SECRET,
        client_id="invented-client",
        client_secret=SECRET,
        token_uri="https://example.invalid/token",
        scopes=[CALENDAR_EVENTS],
        expiry=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
    )
    token = tmp_path / "old-token.json"
    token.write_text(saved.to_json(), encoding="utf-8")

    loaded = load_credentials(token, (CALENDAR_EVENTS,))

    assert loaded.valid and loaded.client_id == "invented-client"


def _record_consents(
    monkeypatch: pytest.MonkeyPatch, *, fails_on: str | None = None
) -> list[tuple[Path, tuple[str, ...]]]:
    asked: list[tuple[Path, tuple[str, ...]]] = []

    def fake_authorize(token_path: Path, scopes: tuple[str, ...]) -> None:
        asked.append((token_path, scopes))
        if fails_on and scopes == (fails_on,):
            raise ConsentError("not granted")

    monkeypatch.setattr(google_consent, "authorize", fake_authorize)
    return asked


def test_consent_covers_every_grant_where_the_runtime_reads_it(
    token_paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _record_consents(monkeypatch)

    assert google_consent.main([]) == 0
    assert asked == [
        (token_paths["gmail"], (GMAIL_READONLY,)),
        (token_paths["calendar"], (CALENDAR_READONLY,)),
        (token_paths["calendar-write"], (CALENDAR_EVENTS,)),
    ]


def test_consent_can_be_limited_to_one_grant(
    token_paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _record_consents(monkeypatch)

    assert google_consent.main(["calendar-write"]) == 0
    assert asked == [(token_paths["calendar-write"], (CALENDAR_EVENTS,))]
    with pytest.raises(SystemExit):
        google_consent.main(["drive"])


def test_a_refused_consent_stops_before_the_next_grant(
    token_paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _record_consents(monkeypatch, fails_on=GMAIL_READONLY)

    assert google_consent.main([]) == 1
    assert len(asked) == 1
