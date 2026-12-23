"""Settings → Security → Password: the route behind the Set password sheet.

The hash file and the webapp config both live under ``tmp_path``, so nothing here
touches the live ``config/`` files.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.webapp.server import create_app
from src import password
from src.web.webapp_config import WebappConfig, load_webapp_config

LOOPBACK = ("127.0.0.1", 5555)
REMOTE = ("203.0.113.5", 5555)
NEW_PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def isolated_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(password.ENV_VAR, str(tmp_path / "app_password.json"))
    monkeypatch.setattr(
        "src.web.webapp_config.DEFAULT_CONFIG_PATH", tmp_path / "webapp_config.json"
    )


def _client(peer: tuple[str, int], *, token: str = "", legacy: str = "") -> TestClient:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token=token, auth_password=legacy)
    return TestClient(app, client=peer)


def test_reads_not_set_until_a_password_is_stored() -> None:
    with _client(LOOPBACK) as c:
        assert c.get("/api/security/password").json() == {"configured": False}


def test_a_legacy_plaintext_password_reads_as_set() -> None:
    with _client(LOOPBACK, legacy="hunter2") as c:
        assert c.get("/api/security/password").json() == {"configured": True}


def test_saved_password_signs_in_without_a_restart() -> None:
    with _client(REMOTE, token="thetoken") as c:
        c.headers["Authorization"] = "Bearer thetoken"
        answer = c.post("/api/security/password", json={"password": NEW_PASSWORD})
        assert answer.status_code == 200
        assert answer.json() == {"restart_needed": False, "access_token_created": False}
        assert c.get("/api/security/password").json() == {"configured": True}
        assert c.post("/api/login", json={"password": NEW_PASSWORD}).json()["token"] == "thetoken"
        assert c.post("/api/login", json={"password": "wrong"}).status_code == 401


def test_terminal_setter_and_the_route_share_one_store() -> None:
    password.set_password(NEW_PASSWORD)
    with _client(REMOTE, token="thetoken") as c:
        assert c.post("/api/login", json={"password": NEW_PASSWORD}).status_code == 200


def test_a_short_password_is_refused_and_stores_nothing() -> None:
    with _client(LOOPBACK) as c:
        assert c.post("/api/security/password", json={"password": "short"}).status_code == 422
        assert c.get("/api/security/password").json() == {"configured": False}


def test_the_route_is_closed_to_an_unauthenticated_remote_caller() -> None:
    with _client(REMOTE, token="thetoken") as c:
        assert c.post("/api/security/password", json={"password": NEW_PASSWORD}).status_code == 401
        assert c.get("/api/security/password").status_code == 401
        assert password.is_configured() is False


def test_a_save_on_an_app_with_no_token_makes_one_and_persists_it() -> None:
    with _client(LOOPBACK) as c:
        answer = c.post("/api/security/password", json={"password": NEW_PASSWORD})
        assert answer.json() == {"restart_needed": False, "access_token_created": True}
        made = c.app.state.webapp_config.auth_token
        assert made
        assert load_webapp_config().auth_token == made
        assert made not in answer.text
        # A second save keeps the token it already has.
        again = c.post("/api/security/password", json={"password": NEW_PASSWORD + "!"})
        assert again.json()["access_token_created"] is False
        assert c.app.state.webapp_config.auth_token == made
