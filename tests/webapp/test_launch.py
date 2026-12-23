"""The webapp child launches through ``app.webapp.serve``: HTTP/2 first, uvicorn as fallback."""

from __future__ import annotations

import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.webapp.manager import WebappManager, WebappManagerConfig, webapp_manager_config
from src.no_window import NEW_GROUP_NO_WINDOW
from src.remote_bind import STATE_OFF, Bind
from src.web.webapp_config import BIND_STATE_ENV, load_webapp_config, save_webapp_config

LOOPBACK_BIND = Bind("127.0.0.1", 18455, STATE_OFF)


def test_command_launches_the_serve_module_with_the_configured_server() -> None:
    cmd = WebappManager(WebappManagerConfig(port=18455))._build_command(LOOPBACK_BIND)
    assert cmd[cmd.index("-m") + 1] == "app.webapp.serve"
    assert cmd[cmd.index("--server") + 1] == "hypercorn"
    fallback = WebappManager(WebappManagerConfig(port=18455, server="uvicorn"))
    fallback_cmd = fallback._build_command(LOOPBACK_BIND)
    assert fallback_cmd[fallback_cmd.index("--server") + 1] == "uvicorn"


def test_config_server_defaults_round_trips_and_rejects_unknown_values(tmp_path: Path) -> None:
    path = tmp_path / "webapp_config.json"
    assert load_webapp_config(path).server == "hypercorn"
    cfg = load_webapp_config(path)
    save_webapp_config(type(cfg)(**{**cfg.__dict__, "server": "uvicorn"}), path)
    assert load_webapp_config(path).server == "uvicorn"
    path.write_text('{"server": "gunicorn"}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_webapp_config(path)


def test_manager_config_reads_webapp_config_and_the_port_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "webapp_config.json"
    path.write_text('{"port": 9001, "server": "uvicorn", "remote_access": false}', encoding="utf-8")
    monkeypatch.setattr("src.web.webapp_config.DEFAULT_CONFIG_PATH", path)
    monkeypatch.delenv("WR_WEBAPP_PORT", raising=False)
    cfg = webapp_manager_config()
    assert (cfg.port, cfg.server, cfg.enabled, cfg.remote_access) == (9001, "uvicorn", True, False)
    monkeypatch.setenv("WR_WEBAPP_PORT", "9002")
    assert webapp_manager_config().port == 9002


def test_serve_foreground_serves_with_the_spawned_childs_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served: list[list[str]] = []
    monkeypatch.setattr("app.webapp.manager.check_tailscale_cert", lambda: None)
    monkeypatch.setattr("app.webapp.manager.resolve_app_bind", lambda port, remote: LOOPBACK_BIND)
    monkeypatch.setattr("app.webapp.serve.main", lambda argv: served.append(argv) or 0)
    monkeypatch.delenv(BIND_STATE_ENV, raising=False)
    manager = WebappManager(WebappManagerConfig(port=18455))
    assert manager.serve_foreground() == 0
    assert served == [manager.serve_args(LOOPBACK_BIND)]
    assert served[0][:4] == ["--host", "127.0.0.1", "--port", "18455"]
    # The in-process app reports the state it was started on, as the spawned child's env does.
    assert os.environ.pop(BIND_STATE_ENV) == STATE_OFF


def test_serve_foreground_refuses_a_disabled_webapp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.webapp.serve.main", lambda argv: pytest.fail("a disabled webapp must not serve")
    )
    assert WebappManager(WebappManagerConfig(enabled=False)).serve_foreground() == 1


def test_start_sets_new_group_no_window_on_windows_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_kwargs: dict[str, object] = {}

    def fake_popen(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        seen_kwargs.clear()
        seen_kwargs.update(kwargs)
        return SimpleNamespace(pid=12345, poll=lambda: None)

    monkeypatch.setattr("app.webapp.manager.cross_process_lock", lambda _name: nullcontext())
    monkeypatch.setattr("app.webapp.manager.subprocess.Popen", fake_popen)
    monkeypatch.setattr(WebappManager, "_resolve_bind", lambda self: LOOPBACK_BIND)
    monkeypatch.setattr(WebappManager, "is_reachable", lambda self: False)
    monkeypatch.setattr(WebappManager, "is_port_in_use", lambda self: False)

    monkeypatch.setattr("app.webapp.manager.sys.platform", "win32")
    WebappManager(WebappManagerConfig(port=18455)).start(wait=False)
    assert seen_kwargs.get("creationflags") == NEW_GROUP_NO_WINDOW

    monkeypatch.setattr("app.webapp.manager.sys.platform", "darwin")
    WebappManager(WebappManagerConfig(port=18455)).start(wait=False)
    assert "creationflags" not in seen_kwargs
