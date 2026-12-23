"""``pid_state`` reads each platform's liveness answer, faked so every branch runs anywhere.

The gate runs on Windows only. Windows asks ``kernel32`` for a process handle and its exit
code; macOS and Linux send signal 0 and read which error comes back.
"""

from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

from src.runs import process_liveness
from src.runs.process_liveness import pid_state, process_alive

PID = 4242
HANDLE = 77
STILL_ACTIVE = 259
ACCESS_DENIED = 5
INVALID_PARAMETER = 87


class _FakeKernel32:
    def __init__(self, handle: int, exit_code: int | None) -> None:
        self.handle = handle
        self.exit_code = exit_code  # None: GetExitCodeProcess itself fails
        self.opened: list[int] = []
        self.closed: list[int] = []

    def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
        self.opened.append(pid)
        return self.handle

    def GetExitCodeProcess(self, handle: int, code_ref: object) -> int:
        if self.exit_code is None:
            return 0
        code_ref._obj.value = self.exit_code  # type: ignore[attr-defined]
        return 1

    def CloseHandle(self, handle: int) -> None:
        self.closed.append(handle)


def _never(*args: object, **kwargs: object) -> None:
    pytest.fail("the probe used the other platform's API")


@pytest.mark.parametrize(
    ("handle", "exit_code", "last_error", "state"),
    [
        (HANDLE, STILL_ACTIVE, 0, True),
        (HANDLE, 0, 0, False),
        (HANDLE, None, 0, None),
        (0, None, INVALID_PARAMETER, False),
        (0, None, ACCESS_DENIED, None),
    ],
    ids=["running", "exited", "exit-code-unreadable", "no-such-process", "access-denied"],
)
def test_win32_reads_the_handle_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    handle: int,
    exit_code: int | None,
    last_error: int,
    state: bool | None,
) -> None:
    kernel32 = _FakeKernel32(handle, exit_code)
    monkeypatch.setattr(process_liveness, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_liveness, "os", SimpleNamespace(kill=_never))
    # Neither attribute exists off Windows, hence raising=False.
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error, raising=False)

    assert pid_state(PID) is state
    assert kernel32.opened == [PID]
    assert kernel32.closed == ([handle] if handle else [])  # an opened handle never leaks


def test_win32_reads_an_unrepresentable_pid_as_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RefusingKernel32(_FakeKernel32):
        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            raise ctypes.ArgumentError("argument 3: OverflowError: int too long to convert")

    kernel32 = _RefusingKernel32(HANDLE, STILL_ACTIVE)
    monkeypatch.setattr(process_liveness, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_liveness, "os", SimpleNamespace(kill=_never))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error: kernel32, raising=False)

    assert pid_state(10**30) is None
    assert process_alive(10**30) is False
    assert kernel32.closed == []


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize(
    ("error", "state"),
    [
        (None, True),
        (ProcessLookupError(3, "No such process"), False),
        (PermissionError(1, "Operation not permitted"), True),  # alive, someone else's
        (OSError(22, "Invalid argument"), None),
        (OverflowError("Python int too large to convert to C long"), None),
    ],
    ids=["signalled", "ESRCH", "EPERM", "EINVAL", "unrepresentable-pid"],
)
def test_posix_reads_the_signal_zero_result(
    monkeypatch: pytest.MonkeyPatch, platform: str, error: Exception | None, state: bool | None
) -> None:
    sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        sent.append((pid, signum))
        if error is not None:
            raise error

    monkeypatch.setattr(process_liveness, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(process_liveness, "os", SimpleNamespace(kill=fake_kill))
    monkeypatch.setattr(ctypes, "WinDLL", _never, raising=False)

    assert pid_state(PID) is state
    assert process_alive(PID) is (state is True)
    assert sent == [(PID, 0), (PID, 0)]  # signal 0 only: the probe never touches the process
