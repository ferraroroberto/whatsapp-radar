"""``WebappManager.is_port_in_use`` reads each platform's ``connect_ex`` result.

The gate runs on Windows only, so every platform's result codes are faked here: a stand-in
socket records the address it was asked to reach and returns the code that platform gives.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from app.webapp import manager
from app.webapp.manager import WebappManager, WebappManagerConfig

PORT = 18455


class _FakeSocket:
    def __init__(self, code: int) -> None:
        self.code = code
        self.address: tuple[str, int] | None = None

    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def settimeout(self, seconds: float) -> None:
        assert seconds > 0  # an unbounded connect would stall the tray's status read

    def connect_ex(self, address: tuple[str, int]) -> int:
        self.address = address
        return self.code


def _probe(monkeypatch: pytest.MonkeyPatch, code: int, host: str) -> tuple[bool, _FakeSocket]:
    fake = _FakeSocket(code)
    monkeypatch.setattr(
        manager,
        "socket",
        SimpleNamespace(
            socket=lambda family, kind: fake,
            AF_INET=socket.AF_INET,
            SOCK_STREAM=socket.SOCK_STREAM,
        ),
    )
    in_use = WebappManager(WebappManagerConfig(host=host, port=PORT)).is_port_in_use()
    return in_use, fake


@pytest.mark.parametrize(
    ("platform", "code", "listening"),
    [
        ("win32", 0, True),
        # Windows retries a refused loopback connect for about 2 s, so at the probe's short
        # timeout a closed port reads as WSAEWOULDBLOCK; a longer one gives WSAECONNREFUSED.
        ("win32", 10035, False),
        ("win32", 10061, False),
        ("darwin", 0, True),
        ("darwin", 61, False),  # ECONNREFUSED
        ("darwin", 35, False),  # EAGAIN: the connect timed out
        ("linux", 0, True),
        ("linux", 111, False),  # ECONNREFUSED
        ("linux", 11, False),  # EAGAIN: the connect timed out
    ],
)
def test_only_a_zero_connect_result_means_listening(
    monkeypatch: pytest.MonkeyPatch, platform: str, code: int, listening: bool
) -> None:
    in_use, _ = _probe(monkeypatch, code, "127.0.0.1")
    assert in_use is listening, f"{platform} connect_ex -> {code}"


@pytest.mark.parametrize(
    ("host", "probed"),
    [("0.0.0.0", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("100.64.0.1", "100.64.0.1")],
)
def test_a_wildcard_bind_is_probed_on_loopback(
    monkeypatch: pytest.MonkeyPatch, host: str, probed: str
) -> None:
    # 0.0.0.0 is a bind address, not a destination: Windows rejects a connect to it.
    _, fake = _probe(monkeypatch, 0, host)
    assert fake.address == (probed, PORT)


def test_the_default_bind_is_addressed_on_loopback() -> None:
    # The default is every interface; the URL the tray opens and probes must still be reachable.
    url = WebappManager(WebappManagerConfig(port=PORT)).base_url
    assert url.endswith(f"://127.0.0.1:{PORT}")
