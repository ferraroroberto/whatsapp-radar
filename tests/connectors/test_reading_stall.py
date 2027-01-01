"""The reading stage: streamed buffer reads and the named timeout."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.cli import stack_watchdog
from src.connector.linked_device import LinkedDeviceConnector
from src.no_window import NO_WINDOW
from src.runs.read_deadline import EXIT_READ_TIMEOUT

REPO_ROOT = Path(__file__).resolve().parents[2]
# Joined to invented ids: no literal reads as an email.
GROUP, LID, DM = "g.us", "lid", "s.whatsapp.net"


def _write(path: Path, rows: list[dict]) -> None:
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8")


def test_buffer_is_streamed_not_loaded_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "chats.ndjson", [{"jid": f"a@{GROUP}", "name": "Class 4A Group"}])
    _write(tmp_path / "messages.ndjson", [{"jid": f"a@{GROUP}", "msg_id": "1", "text": "hi"}])

    def whole_file_read(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("buffer file loaded whole")

    monkeypatch.setattr(Path, "read_text", whole_file_read)
    connector = LinkedDeviceConnector(tmp_path)

    assert [chat.display_name for chat in connector.list_chats()] == ["Class 4A Group"]
    assert len(connector.fetch_messages(f"a@{GROUP}")) == 1


def test_a_line_separator_inside_a_message_keeps_the_row(tmp_path: Path) -> None:
    _write(
        tmp_path / "messages.ndjson",
        [{"jid": f"a@{GROUP}", "msg_id": "1", "text": "one\u2028two"}],
    )
    messages = LinkedDeviceConnector(tmp_path).fetch_messages(f"a@{GROUP}")
    assert [message.text for message in messages] == ["one\u2028two"]


def test_alias_variants_merge_with_the_last_real_name_winning(tmp_path: Path) -> None:
    _write(
        tmp_path / "chats.ndjson",
        [
            {"jid": f"7@{LID}", "name": "Old"},
            {"jid": f"1@{DM}", "name": "New"},
            {"jid": f"7@{LID}", "name": None},
            {"jid": f"7@{LID}", "alias_for": f"1@{DM}"},
        ],
    )
    chats = LinkedDeviceConnector(tmp_path).list_chats()
    assert [(chat.source_chat_id, chat.display_name) for chat in chats] == [(f"1@{DM}", "New")]


def test_a_stalled_read_ends_with_a_reason_and_its_exit_code(tmp_path: Path) -> None:
    script = textwrap.dedent(
        """
        import sys, time
        sys.path.insert(0, sys.argv[1])
        from src.connector.base import ConnectorStatus
        from src.connector.factory import ConnectorBinding
        from src.connector.fixture import FixtureConnector
        from src.db import store
        from src.db.sync import sync_sources
        from pathlib import Path

        class Stalled(FixtureConnector):
            def list_chats(self):
                time.sleep(30)

        binding = ConnectorBinding(source="whatsapp", connector=Stalled())
        sync_sources(
            store.connect(Path(sys.argv[2])),
            [binding],
            operation="scan",
            progress=print,
            read_timeout_seconds=1,
        )
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(REPO_ROOT), str(tmp_path / "t.sqlite3")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**__import__("os").environ, "PYTHONUTF8": "1"},
        timeout=60,
        creationflags=NO_WINDOW,
    )
    assert proc.returncode == EXIT_READ_TIMEOUT, proc.stderr
    assert "reading timed out after 1 s (whatsapp)" in proc.stdout


def test_a_long_run_dumps_its_stack_before_the_job_watchdog_floor() -> None:
    assert stack_watchdog.budget_for("scan") < 300
