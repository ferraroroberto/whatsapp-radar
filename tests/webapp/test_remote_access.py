"""The fleet remote-access rule as this app applies it: where it listens, who signs in, Settings.

Every file the rule reads or writes (the password hash, the webapp config, the certificate
folder) sits under ``tmp_path``, so nothing here touches the live ``config/`` or ``webapp/``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.webapp import manager
from app.webapp.manager import WebappManager, WebappManagerConfig, resolve_app_bind
from app.webapp.server import create_app
from src import password, remote_bind
from src.web.webapp_config import (
    BIND_STATE_ENV,
    WebappConfig,
    load_webapp_config,
    save_webapp_config,
    sign_in_ready,
)

PORT = 18455
LOOPBACK = ("127.0.0.1", 5555)
REMOTE = ("203.0.113.5", 5555)


@pytest.fixture(autouse=True)
def isolated_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Password hash, webapp config and certificate folder under ``tmp_path``; the folder."""
    monkeypatch.setenv(password.ENV_VAR, str(tmp_path / "app_password.json"))
    monkeypatch.setattr(
        "src.web.webapp_config.DEFAULT_CONFIG_PATH", tmp_path / "webapp_config.json"
    )
    cert_dir = tmp_path / "certificates"
    real_resolve = remote_bind.resolve_bind

    def resolve_in_tmp(*args: Any, **kwargs: Any) -> remote_bind.Bind:
        # Fixed names: the sandbox may list a real LAN address, which a test never needs.
        return real_resolve(*args, cert_dir=cert_dir, names=["localhost", "127.0.0.1"], **kwargs)

    monkeypatch.setattr(remote_bind, "resolve_bind", resolve_in_tmp)
    monkeypatch.delenv(BIND_STATE_ENV, raising=False)
    return cert_dir


def _sign_in_set_up(token: str = "thetoken") -> None:
    password.set_password("correct horse battery")
    save_webapp_config(WebappConfig(auth_token=token))


def test_remote_access_is_on_unless_the_config_turns_it_off(tmp_path: Path) -> None:
    path = tmp_path / "webapp_config.json"
    assert load_webapp_config(path).remote_access is True
    save_webapp_config(WebappConfig(remote_access=False), path)
    assert load_webapp_config(path).remote_access is False
    path.write_text('{"host": "100.64.0.1", "port": 9001}', encoding="utf-8")
    # A bind address left in the file is ignored.
    assert load_webapp_config(path).remote_access is True


def test_sign_in_needs_a_password_and_the_token_it_hands_back() -> None:
    assert sign_in_ready(WebappConfig(auth_token="t")) is False
    assert sign_in_ready(WebappConfig(auth_password="legacy")) is False
    assert sign_in_ready(WebappConfig(auth_token="t", auth_password="legacy")) is True
    password.set_password("correct horse battery")
    assert sign_in_ready(WebappConfig()) is False
    assert sign_in_ready(WebappConfig(auth_token="t")) is True


def test_with_no_password_the_app_stays_on_loopback_over_http(isolated_files: Path) -> None:
    save_webapp_config(WebappConfig(auth_token="thetoken"))
    bind = resolve_app_bind(PORT, remote_access=True)
    state = remote_bind.STATE_NO_PASSWORD
    assert (bind.host, bind.scheme, bind.state) == ("127.0.0.1", "http", state)
    assert not isolated_files.exists()  # no certificate is made for an app that stays on this PC


def test_a_password_without_its_token_still_stays_on_loopback() -> None:
    password.set_password("correct horse battery")
    save_webapp_config(WebappConfig(auth_token=""))
    assert resolve_app_bind(PORT, remote_access=True).state == remote_bind.STATE_NO_PASSWORD


def test_with_a_password_and_token_it_listens_on_every_interface_over_https(
    isolated_files: Path,
) -> None:
    _sign_in_set_up()
    bind = resolve_app_bind(PORT, remote_access=True)
    state = remote_bind.STATE_SELF_SIGNED
    assert (bind.host, bind.scheme, bind.state) == ("0.0.0.0", "https", state)
    assert bind.cert == isolated_files / remote_bind.CERT_NAME
    assert bind.cert.is_file()
    again = resolve_app_bind(PORT, remote_access=True)
    # Made once, then reused.
    assert again.cert is not None and again.cert.read_bytes() == bind.cert.read_bytes()


def test_a_certificate_already_in_the_folder_is_the_tailnet_one(isolated_files: Path) -> None:
    _sign_in_set_up()
    resolve_app_bind(PORT, remote_access=True)  # makes the leaf
    cert_path = isolated_files / remote_bind.CERT_NAME
    key_path = isolated_files / remote_bind.KEY_NAME
    cert_path.unlink()
    key_path.unlink()
    # A pair this module did not make is never touched: write one with another common name.
    _write_foreign_pair(cert_path, key_path)
    before = cert_path.read_bytes()
    bind = resolve_app_bind(PORT, remote_access=True)
    assert bind.state == remote_bind.STATE_TAILNET
    assert cert_path.read_bytes() == before


def _write_foreign_pair(cert_path: Path, key_path: Path) -> None:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.example.ts.net")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=90))
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


def test_remote_access_off_keeps_the_app_on_loopback_even_with_a_password() -> None:
    _sign_in_set_up()
    bind = resolve_app_bind(PORT, remote_access=False)
    assert (bind.host, bind.scheme, bind.state) == ("127.0.0.1", "http", remote_bind.STATE_OFF)


def test_the_serve_flags_carry_the_rules_host_and_certificate(isolated_files: Path) -> None:
    _sign_in_set_up()
    mgr = WebappManager(WebappManagerConfig(port=PORT, server="uvicorn"))
    args = mgr.serve_args(resolve_app_bind(PORT, remote_access=True))
    assert args[:4] == ["--host", "0.0.0.0", "--port", str(PORT)]
    assert args[args.index("--ssl-certfile") + 1] == str(isolated_files / remote_bind.CERT_NAME)
    assert args[args.index("--server") + 1] == "uvicorn"


def test_start_hands_the_child_its_bind_state_and_remembers_the_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in_set_up()
    spawned: list[dict[str, Any]] = []

    class _Child:
        pid = 1

        def poll(self) -> None:
            return None

    real_popen = manager.subprocess.Popen

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        if "app.webapp.serve" not in cmd:  # the key permission call shares the module's Popen
            return real_popen(cmd, **kwargs)
        spawned.append({"cmd": cmd, **kwargs})
        return _Child()

    monkeypatch.setattr(manager, "check_tailscale_cert", lambda: None)
    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    mgr = WebappManager(WebappManagerConfig(port=PORT))
    stopped = manager.WebappStatus(False, "none", None, PORT, "", "")
    monkeypatch.setattr(mgr, "status", lambda: stopped)
    monkeypatch.setattr(mgr, "_wait_until_ready", lambda: None)
    mgr.start(wait=True)
    assert spawned[0]["env"][BIND_STATE_ENV] == remote_bind.STATE_SELF_SIGNED
    assert "0.0.0.0" in spawned[0]["cmd"]
    # The tray still dials this PC, never 0.0.0.0.
    assert mgr.base_url == f"https://127.0.0.1:{PORT}"


def _client(peer: tuple[str, int], token: str = "") -> TestClient:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token=token)
    return TestClient(app, client=peer)


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_every_loopback_spelling_is_this_pc_and_signs_in_free(peer: str) -> None:
    with _client((peer, 5555), token="thetoken") as c:
        assert c.get("/api/remote-access").status_code == 200


def test_a_remote_caller_signs_in_and_loopback_does_not() -> None:
    with _client(REMOTE, token="thetoken") as c:
        assert c.get("/api/remote-access").status_code == 401
        signed_in = {"Authorization": "Bearer thetoken"}
        assert c.get("/api/remote-access", headers=signed_in).status_code == 200
    with _client(LOOPBACK, token="thetoken") as c:
        assert c.get("/api/remote-access").status_code == 200


@pytest.mark.parametrize(
    ("state", "words"),
    [
        (remote_bind.STATE_NO_PASSWORD, "Set a password"),
        (remote_bind.STATE_SELF_SIGNED, "tap Proceed"),
        (remote_bind.STATE_TAILNET, "Reachable from your phone"),
        (remote_bind.STATE_OFF, "this PC only"),
    ],
)
def test_settings_says_what_the_started_bind_means(
    monkeypatch: pytest.MonkeyPatch, state: str, words: str
) -> None:
    monkeypatch.setenv(BIND_STATE_ENV, state)
    with _client(LOOPBACK) as c:
        body = c.get("/api/remote-access").json()
    assert body["state"] == state
    assert words in body["hint"]


def test_an_app_started_outside_the_launcher_reports_unknown_not_a_guess() -> None:
    with _client(LOOPBACK) as c:
        body = c.get("/api/remote-access").json()
    assert body["state"] == "unknown"
    assert "not reported" in body["hint"]


def test_saving_a_password_on_an_app_that_started_for_want_of_one_asks_for_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(BIND_STATE_ENV, remote_bind.STATE_NO_PASSWORD)
    with _client(LOOPBACK, token="thetoken") as c:
        answer = c.post("/api/security/password", json={"password": "correct horse battery"})
    assert answer.json()["restart_needed"] is True


def test_saving_a_password_on_an_app_already_remote_needs_no_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(BIND_STATE_ENV, remote_bind.STATE_SELF_SIGNED)
    with _client(LOOPBACK, token="thetoken") as c:
        answer = c.post("/api/security/password", json={"password": "correct horse battery"})
    assert answer.json()["restart_needed"] is False
