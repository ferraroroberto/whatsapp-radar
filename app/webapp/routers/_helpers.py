"""Cross-router helpers — no router imports another router; shared utility
lives here instead.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from src.config import TaskOsConfig, TtsConfig, load_config
from src.db import store
from src.safe_files.safe_body import limited_json

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
# Every JSON body here is a form or a passkey answer, far below this.
MAX_JSON_BYTES = 1024 * 1024


async def maybe_json(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = await limited_json(request, MAX_JSON_BYTES)
            return data if isinstance(data, dict) else {}
        except HTTPException:  # over the limit: tell the caller
            raise
        except Exception:
            return {}
    return {}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def db_path(request: Request) -> Path:
    """Return the DB path for this request.

    Tests and e2e inject a fixture DB via ``app.state.db_path``; production
    falls back to the loaded config.  Centralised here so a change to the
    override mechanism (e.g. an env-override layer) only touches one place.
    """
    path = getattr(request.app.state, "db_path", None)
    return Path(path) if path is not None else load_config().db_path


async def get_conn(request: Request) -> AsyncIterator[sqlite3.Connection]:
    """FastAPI dependency yielding a store connection scoped to the request.

    The single home for the open/close lifecycle that the read/write handlers
    would otherwise repeat as ``conn = store.connect(db_path(request))`` / ``try: …
    finally: conn.close()``.  The connection *setup* itself (row factory, WAL
    pragmas, schema + migrate) already lives in :func:`src.db.store.connect`;
    this dependency owns only the lifecycle, so handlers inject it with
    ``conn: sqlite3.Connection = Depends(get_conn)`` and the connection is
    closed when the request finishes (including on an ``HTTPException``).

    Deliberately ``async``: every consuming handler is ``async`` and runs in the
    event-loop thread, so the connection must be opened (and closed) on that same
    thread — a sync dependency would run in Starlette's threadpool and trip
    sqlite3's ``check_same_thread`` guard. This matches the prior behaviour, where
    each handler called :func:`store.connect` inline on the event-loop thread.
    """
    conn = store.connect(db_path(request))
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def short_lived_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """A store connection scoped to one call, not the whole request.

    ``get_conn`` above deliberately holds its connection open across the
    *entire* request — right for a plain read/write handler, wrong for one
    that must release the connection before a slow hub/TTS network call (the
    handler would otherwise sit on a held sqlite connection for the duration
    of that call). Those handlers can't use ``get_conn`` as a FastAPI
    dependency, so this is the second, explicitly short-lived home for the
    same ``store.connect`` / ``try: … finally: conn.close()`` idiom — used as
    ``with short_lived_conn(request) as conn: …`` instead of repeating the
    open/close inline.
    """
    conn = store.connect(db_path(request))
    try:
        yield conn
    finally:
        conn.close()


def buffer_dir(request: Request) -> Path:
    """Return the sidecar buffer directory for this request.

    Tests and e2e inject the directory via ``app.state.linked_device_dir``;
    production falls back to the loaded config.  Same override pattern as
    :func:`db_path`.
    """
    path = getattr(request.app.state, "linked_device_dir", None)
    return Path(path) if path is not None else load_config().linked_device_dir


def hub_base_url(request: Request) -> str:
    """Return the local-llm-hub base URL for this request.

    Tests inject an override via ``app.state.hub_base_url`` (and the summarize
    endpoint also injects a fake summarizer, so the URL is never dialled in the
    offline suite); production falls back to the loaded config's hub block — the
    same ``:8000`` proxy the classifier and transcription already use.
    """
    base = getattr(request.app.state, "hub_base_url", None)
    return str(base) if base is not None else load_config().hub.base_url


def task_os_config(request: Request) -> TaskOsConfig:
    """Return the task-os export config for this request.

    Tests inject an override via ``app.state.task_os_config``; production falls
    back to the loaded config's ``task_os`` block. Same override pattern as
    :func:`hub_base_url`.
    """
    override = getattr(request.app.state, "task_os_config", None)
    return override if override is not None else load_config().task_os


def loads_json_column(value: Any) -> Any:
    """Parse a stored JSON column, tolerating null/blank/non-JSON values.

    Every JSON column is TEXT written by this app via ``json.dumps``, so a
    parse failure means the value is unexpectedly absent rather than a
    structure worth surfacing raw — treat it as ``None``, same as null/blank.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None


def tts_profiles(request: Request) -> TtsConfig:
    """Return the four summary-speech voice profiles for this request.

    Tests inject an override via ``app.state.tts_profiles``; production falls
    back to the loaded config's ``tts`` block. Same override pattern as
    :func:`hub_base_url`.
    """
    override = getattr(request.app.state, "tts_profiles", None)
    return override if override is not None else load_config().tts
