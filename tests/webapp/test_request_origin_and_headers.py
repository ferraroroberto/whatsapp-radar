"""Auth and response-header rules on the webapp's one middleware stack.

A token in the URL is never read, a write from a page on another origin is refused
even from this PC, and every response carries the frame, nosniff and Referer headers.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.webapp.server import create_app
from src.web.webapp_config import WebappConfig

LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.7", 50000)


def _client(client: tuple[str, int], token: str = "") -> TestClient:
    app = create_app()
    app.state.webapp_config = WebappConfig(auth_token=token)
    return TestClient(app, client=client)


def test_query_string_token_does_not_authenticate() -> None:
    with _client(REMOTE, token="secret") as c:
        assert c.get("/api/version", params={"token": "secret"}).status_code == 401
        ok = c.get("/api/version", headers={"Authorization": "Bearer secret"})
        assert ok.status_code == 200


def test_cross_site_write_from_this_pc_is_refused() -> None:
    with _client(LOOPBACK) as c:
        for headers in (
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Origin": "http://evil.example"},
        ):
            r = c.post("/api/execution/run", json={}, headers=headers)
            assert r.status_code == 403, headers
            assert r.json()["detail"] == "cross-site writes are refused"


def test_same_origin_and_non_browser_writes_are_not_refused_as_cross_site() -> None:
    with _client(LOOPBACK) as c:
        for headers in (
            {},
            {"Sec-Fetch-Site": "same-origin"},
            {"Origin": "http://testserver"},
        ):
            r = c.post("/api/execution/run", json={}, headers=headers)
            assert r.status_code != 403 or r.json().get("detail") != "cross-site writes are refused"


def test_cross_site_read_is_not_refused() -> None:
    with _client(LOOPBACK) as c:
        assert c.get("/api/version", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_every_response_carries_the_security_headers() -> None:
    with _client(REMOTE, token="secret") as c:
        for r in (c.get("/healthz"), c.get("/api/version")):  # the second is a 401
            assert r.headers["X-Frame-Options"] == "DENY"
            assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["Referrer-Policy"] == "no-referrer"
