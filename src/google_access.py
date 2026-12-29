"""This app's Google grants: where each token lives and the clients built on them.

The code that talks to Google is the vendored ``src/google_oauth`` package: one
OAuth client shared by the fleet and kept outside every repo, and one token per
grant, held by this app with the narrowest scope that grant needs. Only what is
this app's own lives here: the three grants, their token paths, where a delete
backs up to, and the one write the shared client has no method for.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from src.config import CalendarConfig, Config, project_root
from src.google_connection_routes import GoogleConnection
from src.google_oauth import (
    CALENDAR_EVENTS,
    CALENDAR_READONLY,
    GMAIL_READONLY,
    CalendarClient,
    DeleteResult,
    build_calendar_client,
    load_credentials,
)
from src.google_oauth.calendar import with_marker
from src.google_oauth.credentials import CredentialLoader, RequestFactory
from src.google_oauth.token_store import UseRecorder
from src.google_oauth.transport import ServiceBuilder, build_service

#: Stamped as ``fleet_app`` on every event this app creates.
APP_NAME = "whatsapp-radar"  # term-app-exempt: this app's fixed identifier

GMAIL_GRANT = "gmail"
CALENDAR_GRANT = "calendar"
CALENDAR_EVENTS_GRANT = "calendar-write"
GRANT_IDS = (GMAIL_GRANT, CALENDAR_GRANT, CALENDAR_EVENTS_GRANT)


def consent_command(grant_id: str) -> str:
    """The command that runs one grant's consent; shown on screen, so it holds no machine path."""
    return rf".venv\Scripts\python.exe -m scripts.google_consent {grant_id}"


def google_connections(config: Config) -> tuple[GoogleConnection, ...]:
    """The app's three grants, as Settings shows them and the consent command mints them."""
    grants = (
        (GMAIL_GRANT, "Gmail", config.gmail.token_path, GMAIL_READONLY),
        (CALENDAR_GRANT, "Calendar", config.calendar.token_path, CALENDAR_READONLY),
        (
            CALENDAR_EVENTS_GRANT,
            "Calendar events",
            config.calendar.write_token_path,
            CALENDAR_EVENTS,
        ),
    )
    return tuple(
        GoogleConnection(
            id=grant_id,
            label=label,
            token_path=token_path,
            scopes=(scope,),
            consent_command=consent_command(grant_id),
        )
        for grant_id, label, token_path, scope in grants
    )


def default_backup_root() -> Path:
    """``data/calendar_backups``, under the git-ignored ``data/`` tree.

    A backup holds real calendar content (titles, addresses), so it must not move
    out of ``data/``.
    """
    return project_root() / "data" / "calendar_backups"


class EventsCalendar(Protocol):
    """What the reminder and travel-block writers use of a Calendar client."""

    def insert_event(self, *, calendar_id: str, event: Mapping[str, Any]) -> dict[str, Any]: ...

    def get_event(self, *, calendar_id: str, event_id: str) -> dict[str, Any]: ...

    def delete_event(
        self,
        event: Mapping[str, Any],
        *,
        calendar_id: str,
        reason: str,
        dry_run: bool = False,
    ) -> DeleteResult: ...

    def add_fleet_marker(
        self, *, calendar_id: str, event: Mapping[str, Any]
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...


class EventsCalendarClient(CalendarClient):  # type: ignore[misc]
    """The shared client plus :meth:`add_fleet_marker`.

    Travel blocks written before this app used the shared client carry only its
    own ``wr_travel_block`` marker, and the shared delete refuses anything
    without the fleet one. Adding it is the one calendar write made outside the
    shared client; the caller proves the event is this app's own block first.
    """

    def __init__(
        self,
        service: Any,
        *,
        backup_root: Path,
        on_success: Callable[[], None] = lambda: None,
    ) -> None:
        super().__init__(service, app=APP_NAME, backup_root=backup_root, on_success=on_success)
        self._events_service = service

    def add_fleet_marker(
        self, *, calendar_id: str, event: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Patch the fleet marker onto ``event``, keeping its other properties."""
        body = {"extendedProperties": with_marker(event, app=APP_NAME)["extendedProperties"]}
        request = {"calendarId": calendar_id, "eventId": str(event["id"]), "body": body}
        patched: dict[str, Any] = self._call(
            lambda: self._events_service.events().patch(**request).execute()
        )
        return patched


def build_read_calendar(calendar: CalendarConfig) -> CalendarClient:
    """A client on the read-only grant."""
    return build_calendar_client(
        calendar.token_path,
        app=APP_NAME,
        scopes=(CALENDAR_READONLY,),
        backup_root=default_backup_root(),
    )


def build_events_calendar(
    calendar: CalendarConfig,
    *,
    backup_root: Path | None = None,
    credential_loader: CredentialLoader | None = None,
    request_factory: RequestFactory | None = None,
    service_builder: ServiceBuilder | None = None,
) -> EventsCalendarClient:
    """A client on the events grant, the only one that can create or delete."""
    token_path = calendar.write_token_path
    credentials = load_credentials(
        token_path,
        (CALENDAR_EVENTS,),
        credential_loader=credential_loader,
        request_factory=request_factory,
    )
    service = build_service("calendar", "v3", credentials, service_builder=service_builder)
    return EventsCalendarClient(
        service,
        backup_root=backup_root or default_backup_root(),
        on_success=UseRecorder(token_path),
    )
