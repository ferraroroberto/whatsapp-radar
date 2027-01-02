"""The sidecar's chats file: no-op rows skipped, compaction, and its one backup.

The writer is ``assets/sidecar/chats-buffer.js``, run here under plain Node; what
it leaves behind is read back with the Python connector that reads it live.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.analysis.classify.classifier import StubClassifier
from src.analysis.scanning.pipeline import scan
from src.connector.linked_device import LinkedDeviceConnector
from src.connector.sidecar import release_compaction_backup
from src.db import store
from src.files.paths import PROJECT_ROOT
from src.no_window import NO_WINDOW
from tests.helpers import review_config

MODULE = PROJECT_ROOT / "assets" / "sidecar" / "chats-buffer.js"
CHATS = "chats.ndjson"
BACKUP = "chats.ndjson.before-first-compaction.bak"
MARKER = "chats-compaction.json"
# Joined to invented ids: no literal reads as an email.
GROUP, LID, DM = "@g.us", "@lid", "@s.whatsapp.net"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")

_DRIVER = """
const { openChatsBuffer } = await import(process.argv[1]);
const [dir, ops, swap] = [process.argv[2], JSON.parse(process.argv[3]), process.argv[4]];
const options = { log: { log: console.log, error() {} }, retryMs: 0 };
if (swap === "fail") options.rename = () => { throw new Error("interrupted"); };
const buffer = openChatsBuffer(dir, options);
for (const [kind, ...args] of ops) {
  if (kind === "chat") buffer.appendChat(args[0], args[1] ?? undefined, args[2]);
  else buffer.appendAlias(args[0], args[1]);
}
"""


def _sidecar(buffer_dir: Path, *ops: list[Any], swap: str = "real") -> str:
    """Start the writer on ``buffer_dir`` (which compacts) and replay ``ops``."""
    return subprocess.run(
        ["node", "--input-type=module", "-e", _DRIVER, MODULE.as_uri(),
         str(buffer_dir), json.dumps(ops), swap],
        check=True, timeout=60, creationflags=NO_WINDOW, capture_output=True, encoding="utf-8",
    ).stdout


def _write(buffer_dir: Path, rows: list[dict[str, Any]], tail: str = "") -> bytes:
    text = "".join(json.dumps(row) + "\n" for row in rows) + tail
    (buffer_dir / CHATS).write_bytes(text.encode("utf-8"))
    return text.encode("utf-8")


def _row_count(buffer_dir: Path) -> int:
    return len((buffer_dir / CHATS).read_bytes().splitlines())


def _chat(jid: str, name: str | None, kind: str = "dm") -> dict[str, Any]:
    return {"jid": jid, "name": name, "type": kind, "ts": "2027-01-01T00:00:00.000Z"}


def _history() -> list[dict[str, Any]]:
    """Repeats, a rename, a nameless echo and two alias variants of one contact."""
    rows = [
        _chat("a" + GROUP, "School Parents Group", "group"),
        _chat("7" + LID, "Old Label"),
        _chat("1" + DM, "New Label"),
        _chat("7" + LID, None),
        _chat("2" + DM, None),
        {"jid": "7" + LID, "alias_for": "1" + DM},
        _chat("a" + GROUP, "Class 4A Group", "group"),
    ]
    return rows * 20


def _view(buffer_dir: Path) -> tuple[list[tuple[str, str, str]], str | None]:
    """What the reader makes of the file: chats, names, types and alias folding."""
    connector = LinkedDeviceConnector(buffer_dir)
    chats = sorted(
        (chat.source_chat_id, chat.display_name, chat.chat_type) for chat in connector.list_chats()
    )
    return chats, connector.canonical_source_id("7" + LID)


@needs_node
def test_an_unchanged_event_adds_no_row(tmp_path: Path) -> None:
    group = "a" + GROUP
    _sidecar(
        tmp_path,
        ["chat", group, "Class 4A Group", "group"],
        ["chat", group, "Class 4A Group", "group"],
        ["chat", group, None, "group"],
        ["alias", "7" + LID, "1" + DM],
        ["alias", "7" + LID, "1" + DM],
    )
    assert _row_count(tmp_path) == 2

    # A restart still knows what the file says.
    _sidecar(tmp_path, ["chat", group, "Class 4A Group", "group"],
             ["alias", "7" + LID, "1" + DM])
    assert _row_count(tmp_path) == 2


@needs_node
def test_a_repeat_that_takes_the_name_back_from_a_variant_is_written(tmp_path: Path) -> None:
    _sidecar(
        tmp_path,
        ["alias", "7" + LID, "1" + DM],
        ["chat", "1" + DM, "Phone Label", "dm"],
        ["chat", "7" + LID, "Hidden Label", "dm"],
        ["chat", "1" + DM, "Phone Label", "dm"],
    )
    assert [name for _, name, _ in _view(tmp_path)[0]] == ["Phone Label"]


@needs_node
def test_compaction_keeps_what_the_reader_sees(tmp_path: Path) -> None:
    original = _write(tmp_path, _history(), tail='{"jid": "torn')
    before = _view(tmp_path)

    _sidecar(tmp_path)

    assert _view(tmp_path) == before
    assert _row_count(tmp_path) < 10
    assert (tmp_path / BACKUP).read_bytes() == original
    assert (tmp_path / MARKER).is_file()


@needs_node
def test_only_the_first_trim_keeps_a_backup(tmp_path: Path) -> None:
    _write(tmp_path, _history())
    _sidecar(tmp_path)
    (tmp_path / BACKUP).unlink()

    _write(tmp_path, _history())
    _sidecar(tmp_path)

    assert _row_count(tmp_path) < 10
    assert not (tmp_path / BACKUP).exists()


@needs_node
def test_an_interrupted_compaction_leaves_the_original(tmp_path: Path) -> None:
    original = _write(tmp_path, _history())

    _sidecar(tmp_path, swap="fail")

    assert (tmp_path / CHATS).read_bytes() == original
    assert not (tmp_path / MARKER).exists()
    assert not list(tmp_path.glob("*.tmp"))


@needs_node
@pytest.mark.parametrize(
    ("age_days", "tail", "released"),
    [(0, "", True), (0, '{"jid": "torn', False), (8, '{"jid": "torn', True)],
)
def test_a_later_start_releases_the_backup(
    tmp_path: Path, age_days: int, tail: str, released: bool
) -> None:
    """A clean read-back drops it; an unclean one keeps it for a week."""
    _write(tmp_path, [_chat("a" + GROUP, "Class 4A Group", "group")], tail=tail)
    _trimmed(tmp_path, datetime.now(UTC) - timedelta(days=age_days, minutes=1))

    # The swap fails, so a torn line stays in the file and the read-back is unclean.
    said = _sidecar(tmp_path, swap="fail")

    assert (tmp_path / BACKUP).exists() is not released
    assert ("Removed the chats backup" in said) is released


def _trimmed(buffer_dir: Path, at: datetime) -> None:
    (buffer_dir / BACKUP).write_text("{}\n", encoding="utf-8")
    (buffer_dir / MARKER).write_text(
        json.dumps({"compacted_at": at.isoformat()}), encoding="utf-8"
    )


def test_the_backup_outlives_a_read_that_started_before_the_trim(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    _trimmed(tmp_path, now)

    assert not release_compaction_backup(tmp_path, now - timedelta(seconds=1))
    assert (tmp_path / BACKUP).is_file()
    assert release_compaction_backup(tmp_path, now + timedelta(seconds=1))
    assert not (tmp_path / BACKUP).exists()


def test_an_unreadable_marker_keeps_the_backup(tmp_path: Path) -> None:
    _trimmed(tmp_path, datetime.now(UTC))
    (tmp_path / MARKER).write_text("not json", encoding="utf-8")

    assert not release_compaction_backup(tmp_path, datetime.now(UTC) + timedelta(days=1))
    assert (tmp_path / BACKUP).is_file()


@pytest.mark.parametrize(("mode", "released"), [("live", True), ("process", False)])
def test_only_a_live_scan_releases_the_backup(
    tmp_path: Path, mode: str, released: bool
) -> None:
    config = replace(
        review_config(tmp_path), connector="linked_device", sync_settle_seconds=0
    )
    buffer_dir = config.linked_device_dir
    buffer_dir.mkdir()
    _write(buffer_dir, [_chat("a" + GROUP, "Class 4A Group", "group")])
    (buffer_dir / "status.json").write_text(
        json.dumps({"paired": True, "connected": True,
                    "last_update": datetime.now(UTC).isoformat()}),
        encoding="utf-8",
    )
    _trimmed(buffer_dir, datetime.now(UTC) - timedelta(minutes=1))
    conn = store.connect(config.db_path)

    scan(conn, config, mode=mode, classifier=StubClassifier(), deliver=False)

    assert (buffer_dir / BACKUP).exists() is not released
