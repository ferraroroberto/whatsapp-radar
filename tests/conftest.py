"""Shared pytest fixtures: an in-temp SQLite store ingested from the fixture connector."""

from __future__ import annotations

import atexit
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.webapp import runs as webapp_runs
from src.connector.fixture import FixtureConnector
from src.db import store
from src.hub import hub_client
from tests.helpers import ingest_all

# Set at conftest import time — before any test module imports `app.webapp.server`
# (whose module-level `create_app()` attaches the file logger) — so the suite never
# writes into the real `webapp/` log directory (#351). Empty string disables it.
os.environ.setdefault("WR_LOG_DIR", "")
# No test process builds the ES-module bundle (a Node build per app boot): the page serves
# the separate modules unless a test switches the build on itself.
os.environ.setdefault("WR_JS_BUNDLE", "off")
# No test process fetches or pulls the real checkout at app start; the startup-update
# test switches the check on itself with the git work faked.
os.environ["WR_STARTUP_UPDATE"] = "off"

# The login password hash (src/password.py) is read on every login, so a run
# must never see the live config/app_password.json: point it at a file that
# does not exist. Assigned, not defaulted, so no outer value reaches the live
# file; servers the suite spawns inherit it.
def _session_temp_dir(prefix: str) -> Path:
    """A temp dir created at import (the env vars below must precede any `app.webapp.server`
    import) and removed when the test process exits, so a gate run leaves nothing in the
    system temp folder. Best effort: a handle still open at exit must not fail the run."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path


_PASSWORD_DIR = _session_temp_dir("whatsapp-radar-password-")
os.environ["APP_PASSWORD_FILE"] = str(_PASSWORD_DIR / "app_password.json")
# Same reason for the usage log (#386): `create_app()` mounts it at import, and it must
# not land in the real fleet runtime-data directory.
_usage_dir = _session_temp_dir("wr-usage-")
os.environ.setdefault("WR_USAGE_DB_PATH", str(_usage_dir / "usage.sqlite3"))


@pytest.fixture(autouse=True)
def isolated_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test's ``load_config()`` off the real database.

    Autouse and repo-wide for the same reason as ``isolated_runs_dir`` below:
    ``create_app()`` calls ``load_config()`` at startup, so any test building the
    app without pinning a path resolved the developer's actual store. That was
    quietly true before — it is what left a stray ``src/data/whatsapp-radar.sqlite3``
    in the checkout — and pointing the default at the shared fleet runtime-data
    root would put those writes beside every other app's live data.

    ``WR_DB_PATH`` is the highest-precedence layer (see :mod:`src.runtime_data`),
    so this wins over config; a test passing an explicit path to ``store.connect``
    bypasses ``load_config`` entirely and is unaffected.
    """
    target = tmp_path / "config-default.sqlite3"
    monkeypatch.setenv("WR_DB_PATH", str(target))
    return target


@pytest.fixture(autouse=True)
def isolated_runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test's run records out of the real ``webapp/runs/``.

    Autouse and repo-wide because since #233 the CLI writes a run record of its
    own: any test calling ``cli.main(["traffic-check", ...])`` would otherwise
    litter the developer's actual run history — and then be read back by the
    next Execution-tab poll as if it were a real run. Tests that need to inspect
    the directory can take this fixture (or patch ``RUNS_DIR`` themselves, which
    still wins, both being function-scoped).
    """
    target = tmp_path / "webapp-runs"
    monkeypatch.setattr(webapp_runs, "RUNS_DIR", target)
    return target


@pytest.fixture(autouse=True)
def hub_model_list_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the served-model check off a hub that happens to run on this machine.

    "Not read" lets every faked hub call go out; a test of the check itself restores
    the real reader.
    """
    monkeypatch.setattr(hub_client, "served_models", lambda _base_url, _feature: None)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(tmp_path / "test.sqlite3")
    yield connection
    connection.close()


@pytest.fixture
def ingested_conn(conn: sqlite3.Connection) -> sqlite3.Connection:
    ingest_all(conn, FixtureConnector())
    return conn


@pytest.fixture(autouse=True)
def no_real_telegram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the Bot API endpoint at an unresolvable host so no test can send a message.

    A test that exercises delivery stubs ``urlopen`` (so the endpoint never matters);
    one that forgets to gets a connection failure surfaced as ``NotifierError``
    instead of a real message to the operator's chat.
    """
    from src.notify import telegram as telegram_mod

    monkeypatch.setattr(telegram_mod, "_API", "http://telegram.invalid/bot{token}/sendMessage")
