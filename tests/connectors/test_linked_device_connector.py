"""LinkedDeviceConnector reads the sidecar's NDJSON buffer — read-only, deduped.

Uses only sanitized generic data (no real chat names, numbers, or message text).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.connector import sidecar
from src.connector.linked_device import LinkedDeviceConnector

# The chat network's address hosts, joined to invented numbers: no literal reads as an email.
DM, OLD_DM, GROUP, LID = "s.whatsapp.net", "c.us", "g.us", "lid"


def _write_buffer(
    buffer_dir: Path,
    *,
    chats: list[dict],
    messages: list[dict],
    status: dict | None = None,
) -> None:
    buffer_dir.mkdir(parents=True, exist_ok=True)
    (buffer_dir / "chats.ndjson").write_text(
        "".join(json.dumps(c) + "\n" for c in chats), encoding="utf-8"
    )
    (buffer_dir / "messages.ndjson").write_text(
        "".join(json.dumps(m) + "\n" for m in messages), encoding="utf-8"
    )
    if status is not None:
        (buffer_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")


def test_connector_is_read_only() -> None:
    connector = LinkedDeviceConnector(Path("."))
    for forbidden in ("send", "send_message", "react", "mark_read", "delete"):
        assert not hasattr(connector, forbidden)


def test_status_not_started(tmp_path: Path) -> None:
    status = LinkedDeviceConnector(tmp_path).status()
    assert status.connected is False
    assert "sidecar not started" in status.detail


def test_status_fresh_and_stale(tmp_path: Path) -> None:
    fresh = {
        "paired": True,
        "connected": True,
        "last_update": datetime.now(UTC).isoformat(),
        "chats": 2,
        "messages": 5,
    }
    _write_buffer(tmp_path, chats=[], messages=[], status=fresh)
    assert LinkedDeviceConnector(tmp_path).status().connected is True

    stale = dict(fresh, last_update=(datetime.now(UTC) - timedelta(minutes=10)).isoformat())
    _write_buffer(tmp_path, chats=[], messages=[], status=stale)
    result = LinkedDeviceConnector(tmp_path).status()
    assert result.connected is False
    assert "stale" in result.detail


def _heartbeat(*, paired: bool, connected: bool, fresh: bool) -> dict:
    age = timedelta(seconds=0) if fresh else timedelta(minutes=10)
    return {
        "paired": paired,
        "connected": connected,
        "last_update": (datetime.now(UTC) - age).isoformat(),
        "chats": 0,
        "messages": 0,
    }


@pytest.mark.parametrize(
    ("state", "status_fields", "expect_connected"),
    [
        (sidecar.STATE_STOPPED, None, False),
        (sidecar.STATE_NEEDS_QR, {"paired": False, "connected": False, "fresh": True}, False),
        (sidecar.STATE_STALE, {"paired": True, "connected": True, "fresh": False}, False),
        (sidecar.STATE_CONNECTING, {"paired": True, "connected": False, "fresh": True}, False),
        (sidecar.STATE_RUNNING, {"paired": True, "connected": True, "fresh": True}, True),
    ],
)
def test_status_maps_from_sidecar_state(
    tmp_path: Path,
    state: str,
    status_fields: dict | None,
    expect_connected: bool,
) -> None:
    """One derivation: ``status()`` agrees with ``sidecar_state()`` in every state."""
    if status_fields is not None:
        _write_buffer(tmp_path, chats=[], messages=[], status=_heartbeat(**status_fields))
    info = sidecar.sidecar_state(tmp_path)
    assert info.state == state

    result = LinkedDeviceConnector(tmp_path).status()
    assert result.connected is expect_connected
    assert result.detail == info.detail


def test_list_chats_last_write_wins(tmp_path: Path) -> None:
    _write_buffer(
        tmp_path,
        chats=[
            {"jid": f"123@{GROUP}", "name": "Class 4A Group", "type": "group"},
            {"jid": f"123@{GROUP}", "name": None, "type": "group"},  # later event without a name
            {"jid": f"456@{DM}", "name": "Ana", "type": "dm"},
        ],
        messages=[],
    )
    chats = {c.source_chat_id: c for c in LinkedDeviceConnector(tmp_path).list_chats()}
    assert chats[f"123@{GROUP}"].display_name == "Class 4A Group"  # name retained
    assert chats[f"123@{GROUP}"].chat_type == "group"
    assert chats[f"456@{DM}"].chat_type == "dm"


def test_fetch_messages_dedupes_and_orders(tmp_path: Path) -> None:
    _write_buffer(
        tmp_path,
        chats=[{"jid": f"123@{GROUP}", "name": "Class 4A Group", "type": "group"}],
        messages=[
            {"jid": f"123@{GROUP}", "msg_id": "B", "ts": "2026-06-10T10:01:00+00:00",
             "sender": "Parent", "text": "second", "type": "text"},
            {"jid": f"123@{GROUP}", "msg_id": "A", "ts": "2026-06-10T10:00:00+00:00",
             "sender": "Parent", "text": "first", "type": "text"},
            {"jid": f"123@{GROUP}", "msg_id": "A", "ts": "2026-06-10T10:00:00+00:00",
             "sender": "Parent", "text": "first (edited)", "type": "edited"},
            {"jid": f"999@{GROUP}", "msg_id": "Z", "ts": "2026-06-10T10:02:00+00:00",
             "sender": "Other", "text": "other chat", "type": "text"},
        ],
    )
    messages = LinkedDeviceConnector(tmp_path).fetch_messages(f"123@{GROUP}")
    assert [m.source_message_id for m in messages] == ["A", "B"]  # ordered, other chat excluded
    assert messages[0].text == "first (edited)"  # last write wins
    assert messages[0].message_type == "edited"


def test_fetch_messages_missing_chat_is_empty(tmp_path: Path) -> None:
    _write_buffer(tmp_path, chats=[], messages=[])
    assert LinkedDeviceConnector(tmp_path).fetch_messages(f"nope@{GROUP}") == []


def test_jid_variants_associate_to_one_chat(tmp_path: Path) -> None:
    # Same identity arrives device-scoped and via the legacy @c.us domain; both
    # must fold onto the canonical phone JID so neither strands its messages (#23).
    _write_buffer(
        tmp_path,
        chats=[{"jid": f"44123@{DM}", "name": "Ana", "type": "dm"}],
        messages=[
            {"jid": f"44123:7@{DM}", "msg_id": "A", "ts": "2026-06-10T10:00:00+00:00",
             "sender": "Ana", "text": "hi", "type": "text"},
            {"jid": f"44123@{OLD_DM}", "msg_id": "B", "ts": "2026-06-10T10:01:00+00:00",
             "sender": "Ana", "text": "again", "type": "text"},
        ],
    )
    connector = LinkedDeviceConnector(tmp_path)
    chats = {c.source_chat_id: c for c in connector.list_chats()}
    assert set(chats) == {f"44123@{DM}"}  # variants collapsed to one row
    assert chats[f"44123@{DM}"].display_name == "Ana"
    msgs = connector.fetch_messages(f"44123@{DM}")
    assert [m.source_message_id for m in msgs] == ["A", "B"]  # both variants associated


def test_lid_alias_folds_messages_onto_phone_chat(tmp_path: Path) -> None:
    # The sidecar emits an alias row pairing a contact's @lid form with its phone
    # JID; messages keyed under the @lid must associate to the named phone chat (#23).
    _write_buffer(
        tmp_path,
        chats=[
            {"jid": f"44999@{DM}", "name": "School Office", "type": "dm"},
            {"jid": f"771122@{LID}", "alias_for": f"44999@{DM}"},
        ],
        messages=[
            {"jid": f"771122@{LID}", "msg_id": "A", "ts": "2026-06-10T09:00:00+00:00",
             "sender": "School Office", "text": "term dates", "type": "text"},
        ],
    )
    connector = LinkedDeviceConnector(tmp_path)
    chats = {c.source_chat_id: c for c in connector.list_chats()}
    assert f"771122@{LID}" not in chats  # the alias never surfaces as its own chat
    assert chats[f"44999@{DM}"].display_name == "School Office"
    msgs = connector.fetch_messages(f"44999@{DM}")
    assert [m.source_message_id for m in msgs] == ["A"]
    # Looking the chat up by its @lid form resolves to the same messages.
    assert [m.source_message_id for m in connector.fetch_messages(f"771122@{LID}")] == ["A"]


def test_unnamed_dm_falls_back_to_formatted_number(tmp_path: Path) -> None:
    # A DM the sidecar never labelled and that carries no push name must show a
    # readable +number, never the raw <number>@s.whatsapp.net JID (#22).
    _write_buffer(
        tmp_path,
        chats=[{"jid": f"44555000@{DM}", "name": None, "type": "dm"}],
        messages=[],
    )
    chat = LinkedDeviceConnector(tmp_path).list_chats()[0]
    assert chat.display_name == "+44555000"


def test_unnamed_dm_derives_name_from_push_name(tmp_path: Path) -> None:
    # No saved contact name, but the remote's push name on a message names the DM (#22).
    _write_buffer(
        tmp_path,
        chats=[{"jid": f"44777@{DM}", "name": None, "type": "dm"}],
        messages=[
            {"jid": f"44777@{DM}", "msg_id": "A", "ts": "2026-06-10T08:00:00+00:00",
             "sender": "me", "text": "hello?", "type": "text", "raw": {"from_me": True}},
            {"jid": f"44777@{DM}", "msg_id": "B", "ts": "2026-06-10T08:01:00+00:00",
             "sender": "Coach Pat", "text": "yes", "type": "text", "raw": {"from_me": False}},
        ],
    )
    chat = LinkedDeviceConnector(tmp_path).list_chats()[0]
    assert chat.display_name == "Coach Pat"  # remote push name, not "me" or +number


def test_sender_label_falls_back_to_participant(tmp_path: Path) -> None:
    # History-synced group messages lack a push name; the participant JID in raw
    # is humanized so the conversation overlay attributes the sender (#22).
    _write_buffer(
        tmp_path,
        chats=[{"jid": f"123@{GROUP}", "name": "Class 4A Group", "type": "group"}],
        messages=[
            {"jid": f"123@{GROUP}", "msg_id": "A", "ts": "2026-06-10T10:00:00+00:00",
             "sender": None, "text": "history line", "type": "text",
             "raw": {"from_me": False, "participant": f"44321@{DM}"}},
            {"jid": f"123@{GROUP}", "msg_id": "B", "ts": "2026-06-10T10:01:00+00:00",
             "sender": None, "text": "mine", "type": "text", "raw": {"from_me": True}},
        ],
    )
    fetched = LinkedDeviceConnector(tmp_path).fetch_messages(f"123@{GROUP}")
    msgs = {m.source_message_id: m for m in fetched}
    assert msgs["A"].sender_label == "+44321"  # humanized participant
    assert msgs["B"].sender_label == "me"  # own message
