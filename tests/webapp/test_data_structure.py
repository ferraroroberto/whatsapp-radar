"""``GET /api/schema``: this app's own two databases, their structure and nothing else.

The vendored reader is covered upstream; these pin what is this app's own: the
route follows the bearer gate, reads the files the app writes, sends no row and
no path, and leaves nothing beside a database.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.webapp.server import create_app
from src.webapp_config import WebappConfig

LOOPBACK = ("127.0.0.1", 5555)
REMOTE = ("203.0.113.5", 5555)


def _client(client: tuple[str, int], messages: Path, usage: Path) -> TestClient:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token="s3cret", auth_password="")
    app.state.db_path = messages
    app.state.usage_db_path = usage
    return TestClient(app, client=client)


def _closed_wal_database(path: Path) -> None:
    """The case where a plain read-only open writes ``-wal`` and ``-shm``."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE messages (chat_id INTEGER, body TEXT)")
        conn.execute("INSERT INTO messages VALUES (1, 'a-value-from-a-row')")
        conn.commit()


def test_the_route_sends_the_structure_no_row_and_creates_no_file(tmp_path: Path) -> None:
    messages = tmp_path / "radar.sqlite3"
    _closed_wal_database(messages)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    assert list(before) == ["radar.sqlite3"]

    reply = _client(LOOPBACK, messages, tmp_path / "usage.sqlite3").get("/api/schema")

    assert reply.status_code == 200
    assert reply.headers["cache-control"] == "no-store"
    store, usage = reply.json()["databases"]
    assert (store["id"], store["label"], store["state"]) == ("messages", "Messages", "ok")
    assert [table["name"] for table in store["tables"]] == ["chats", "messages"]
    assert (usage["id"], usage["state"], usage["reason"], usage["tables"]) == (
        "usage", "unknown", "missing", None,
    )
    assert "a-value-from-a-row" not in reply.text
    assert json.dumps(str(tmp_path))[1:-1] not in reply.text
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("settles", [True, False])
def test_a_wal_with_no_shm_is_read_again_before_it_reads_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settles: bool
) -> None:
    messages = tmp_path / "radar.sqlite3"
    _closed_wal_database(messages)
    # What a writer leaves for an instant while it opens or closes the file.
    wal = tmp_path / "radar.sqlite3-wal"
    wal.touch()
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        if settles:
            wal.unlink(missing_ok=True)

    monkeypatch.setattr("app.webapp.routers.data_structure.time.sleep", pause)
    client = _client(LOOPBACK, messages, tmp_path / "usage.sqlite3")
    store = client.get("/api/schema").json()["databases"][0]

    if settles:
        assert (store["state"], len(pauses)) == ("ok", 1)
    else:
        assert (store["state"], store["reason"], len(pauses)) == ("unknown", "needs-recovery", 4)


def test_remote_caller_needs_the_bearer_token(tmp_path: Path) -> None:
    client = _client(REMOTE, tmp_path / "radar.sqlite3", tmp_path / "usage.sqlite3")
    assert client.get("/api/schema").status_code == 401
    assert client.get("/api/schema", headers={"Authorization": "Bearer s3cret"}).status_code == 200
