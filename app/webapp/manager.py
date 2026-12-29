"""Webapp process manager — adopt-or-spawn for the HTTP/2 webapp.

``status()`` probes ``/healthz`` + a TCP fallback, ``start()`` adopts an
already-listening uvicorn or spawns one, ``stop()`` only terminates a process
this manager owns. Used by the tray so launching ``tray.bat`` brings the webapp
up; ``scripts/webapp.bat`` is the "server only, no tray" alternative.

Where the webapp listens is the vendored fleet rule's call (``src/remote_bind.py``):
``resolve_app_bind`` feeds it this app's inputs and every spawn path asks it, so the
tray and the bat cannot disagree on host, scheme or certificate.
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

import requests

from app.tray import cloudflared_proc
from app.tray.single_instance import cross_process_lock
from src import remote_bind
from src.files.paths import PROJECT_ROOT
from src.no_window import NEW_GROUP_NO_WINDOW, NO_WINDOW
from src.remote_bind import Bind
from src.web.webapp_config import BIND_STATE_ENV, load_webapp_config, sign_in_ready

logger = logging.getLogger(__name__)

# Outer bound on the boot-time `gen_tailscale_cert.py --check`. A stated guess, not a
# measurement: a no-op check returns at once and a renewal is one `tailscale cert`
# round-trip to Let's Encrypt, so 90 s leaves slack for a slow link while a hung
# tailscaled cannot stall an unattended tray/webapp boot (the check is best-effort).
TAILSCALE_CERT_CHECK_TIMEOUT_SECONDS = 90

OWNERSHIP_NONE = "none"
OWNERSHIP_OURS = "ours"
OWNERSHIP_EXTERNAL = "external"

# Every probe and URL the tray opens dials this PC; the address the app *listens* on is the rule's.
DIAL_HOST = remote_bind.LOOPBACK


@dataclass(frozen=True)
class WebappManagerConfig:
    """Runtime knobs read from the config's ``webapp`` section."""

    enabled: bool = True
    port: int = 8455
    startup_timeout_seconds: float = 15.0
    request_timeout_seconds: float = 1.0
    poll_interval_seconds: float = 0.4
    # hypercorn serves HTTP/2 over the certificate; uvicorn is the HTTP/1.1 fallback.
    server: str = "hypercorn"
    # The config's ``remote_access``: on unless it turns it off (src/remote_bind.py).
    remote_access: bool = True


def webapp_manager_config() -> WebappManagerConfig:
    """The manager config from ``webapp_config.json``; ``WR_WEBAPP_PORT`` overrides the port."""
    wcfg = load_webapp_config()
    return WebappManagerConfig(
        enabled=wcfg.enabled,
        port=int(os.environ.get("WR_WEBAPP_PORT", wcfg.port)),
        server=wcfg.server,
        remote_access=wcfg.remote_access,
    )


@dataclass
class WebappStatus:
    running: bool
    ownership: str
    pid: int | None
    port: int
    base_url: str
    detail: str


def _probe_url(scheme: str, port: int) -> str:
    return f"{scheme}://{DIAL_HOST}:{port}"


def resolve_app_bind(port: int, remote_access: bool) -> Bind:
    """Where the webapp listens: the fleet rule over this app's remote-access setting and sign-in.

    Makes the self-signed certificate when the rule needs one and none is in
    ``webapp/certificates/``. An app with no password, or one without its token, stays on
    this PC and says so in Settings.
    """
    bind = remote_bind.resolve_bind(
        port, remote_access=remote_access, password_set=sign_in_ready(load_webapp_config())
    )
    hint = remote_bind.hint(bind.state)
    logger.info(f"ℹ️ remote access: {bind.state} on {bind.host}:{bind.port} ({hint})")
    if remote_access and bind.state in (remote_bind.STATE_NO_PASSWORD, remote_bind.STATE_NO_CERT):
        logger.warning(f"⚠️ remote access is on, app stays on this PC ({bind.state}): {hint}")
    return bind


def check_tailscale_cert() -> None:
    """Auto-renew a Tailscale cert expiring within 30 days, before uvicorn
    binds. No-op on a self-signed cert or when no
    cert exists; best-effort — a cert problem must never block startup.
    """
    script = PROJECT_ROOT / "scripts" / "gen_tailscale_cert.py"
    if not script.exists() or not (remote_bind.CERT_DIR / remote_bind.CERT_NAME).is_file():
        return
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--check"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TAILSCALE_CERT_CHECK_TIMEOUT_SECONDS,
            cwd=str(PROJECT_ROOT),
            creationflags=NO_WINDOW,
        )
        out = (result.stdout or "").strip()
        if out:
            logger.info(f"🔐 tailscale cert check: {out}")
    except Exception as exc:
        logger.warning(f"⚠️  tailscale cert check failed (ignored): {exc}")


class WebappManager:
    def __init__(self, config: WebappManagerConfig | None = None) -> None:
        self.config = config or WebappManagerConfig()
        self._proc: subprocess.Popen[bytes] | None = None
        # The bind this manager last started the webapp on; None before the first start.
        self._bind: Bind | None = None
        # The scheme the webapp last answered on, which also covers one adopted from another start.
        self._seen_scheme: str | None = None
        self._session = requests.Session()
        # probe-fake-exempt: comment-only change, the probe itself is untouched
        # security-exempt: own server on 127.0.0.1; the certificate names the tailnet host
        self._session.verify = False
        try:
            import urllib3
            from urllib3.exceptions import InsecureRequestWarning

            urllib3.disable_warnings(InsecureRequestWarning)
        except Exception:
            pass

    @property
    def scheme(self) -> str:
        """The scheme this PC dials: what answered last, else the started bind's, else HTTP."""
        if self._seen_scheme:
            return self._seen_scheme
        return self._bind.scheme if self._bind else "http"

    @property
    def base_url(self) -> str:
        return _probe_url(self.scheme, self.config.port)

    def is_reachable(self) -> bool:
        for scheme in ("https", "http"):
            url = _probe_url(scheme, self.config.port) + "/healthz"
            try:
                # security-exempt: the probe dials this app's own configured port on the loopback
                # host; no request or page data reaches the URL.
                # probe-fake-exempt: comment-only change; the probe logic is untouched.
                r = self._session.get(url, timeout=self.config.request_timeout_seconds)
                if r.status_code == 200:
                    self._seen_scheme = scheme
                    return True
            except requests.RequestException:
                continue
        return False

    def is_port_in_use(self) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            return s.connect_ex((DIAL_HOST, self.config.port)) == 0

    def status(self) -> WebappStatus:
        running_here = self._proc is not None and self._proc.poll() is None
        reachable = self.is_reachable() or self.is_port_in_use()

        if running_here and reachable and self._proc is not None:
            return WebappStatus(
                running=True,
                ownership=OWNERSHIP_OURS,
                pid=self._proc.pid,
                port=self.config.port,
                base_url=self.base_url,
                detail="running (started by this process)",
            )
        if reachable:
            return WebappStatus(
                running=True,
                ownership=OWNERSHIP_EXTERNAL,
                pid=None,
                port=self.config.port,
                base_url=self.base_url,
                detail="running (external — adopted)",
            )
        return WebappStatus(
            running=False,
            ownership=OWNERSHIP_NONE,
            pid=None,
            port=self.config.port,
            base_url=self.base_url,
            detail="not running",
        )

    def start(self, wait: bool = True) -> WebappStatus:
        if not self.config.enabled:
            logger.info("ℹ️  Webapp is disabled in config (webapp.enabled=false)")
            return self.status()

        # Race-safe adopt-or-spawn: serialize the
        # status()-then-Popen critical section across processes so two trays
        # starting at once cannot both spawn uvicorn. The loser blocks, then
        # re-checks below and adopts the now-listening webapp. The lock is held
        # through _wait_until_ready so a serialized caller sees a bound port.
        # cross_process_lock fails open (Windows mutex glitch / non-Windows), so
        # it never blocks startup. Vendored byte-identical from the scaffold.
        # term-app-exempt: this app's fixed identifier; probe-fake-exempt: only this comment added
        with cross_process_lock(rf"Global\whatsapp-radar-webapp-start-{self.config.port}"):
            current = self.status()
            if current.running and current.ownership == OWNERSHIP_OURS:
                logger.info(f"ℹ️  Webapp already {current.detail}")
                return current
            if current.running:
                logger.info(f"🔗 Adopting external webapp at {current.base_url}")
                return current

            bind = self._resolve_bind()
            cmd = self._build_command(bind)
            logger.info(f"🚀 Starting webapp: {' '.join(cmd)}")

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env[BIND_STATE_ENV] = bind.state

            try:
                popen_kwargs: dict[str, Any] = dict(
                    cwd=str(PROJECT_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = NEW_GROUP_NO_WINDOW
                self._proc = subprocess.Popen(cmd, **popen_kwargs)
            except FileNotFoundError as exc:
                raise RuntimeError(f"❌ python launcher not found: {exc}") from exc
            except Exception as exc:
                raise RuntimeError(f"❌ failed to launch webapp: {exc}") from exc

            if wait:
                self._wait_until_ready()
            return self.status()

    def restart(self, wait: bool = True) -> WebappStatus:
        status = self.status()
        if status.running and status.ownership == OWNERSHIP_EXTERNAL:
            raise RuntimeError(
                "Webapp is running but was started externally — cannot restart from here"
            )
        if status.running:
            self.stop()
        return self.start(wait=wait)

    def stop(self) -> WebappStatus:
        status = self.status()
        if status.ownership == OWNERSHIP_EXTERNAL:
            logger.info("✋ Leaving external webapp running (not ours)")
            return status
        if not status.running or self._proc is None:
            return status

        p = self._proc
        try:
            cloudflared_proc.stop_proc(p, "webapp")
        finally:
            self._proc = None

        return WebappStatus(
            running=False,
            ownership=OWNERSHIP_NONE,
            pid=None,
            port=self.config.port,
            base_url=self.base_url,
            detail="stopped",
        )

    def _resolve_bind(self) -> Bind:
        """Renew a tailnet certificate, then ask the rule where to listen; kept for the URLs."""
        check_tailscale_cert()
        self._bind = resolve_app_bind(self.config.port, self.config.remote_access)
        self._seen_scheme = None
        return self._bind

    def serve_args(self, bind: Bind) -> list[str]:
        """The ``app.webapp.serve`` flags: the rule's host, port, certificate, then this app's."""
        return [*bind.serve_args(), "--log-level", "warning", "--server", self.config.server]

    def _build_command(self, bind: Bind) -> list[str]:
        return [sys.executable, "-m", "app.webapp.serve", *self.serve_args(bind)]

    def serve_foreground(self) -> int:
        """Serve in this process until it is stopped; the standalone ``scripts/webapp.bat`` path.

        Same flags as the spawned child, so the bat and the tray cannot disagree on
        host, port, server or TLS. A disabled webapp is not started.
        """
        if not self.config.enabled:
            logger.error("❌ Webapp is disabled in config (webapp.enabled=false)")
            return 1
        from app.webapp import serve

        bind = self._resolve_bind()
        os.environ[BIND_STATE_ENV] = bind.state
        logger.info(f"🚀 Serving webapp at {bind.local_url}")
        return serve.main(self.serve_args(bind))

    def _wait_until_ready(self) -> None:
        deadline = time.time() + self.config.startup_timeout_seconds
        while time.time() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                raise RuntimeError("❌ webapp uvicorn exited before becoming ready")
            if self.is_reachable():
                logger.info(f"✅ Webapp ready at {self.base_url}")
                return
            time.sleep(self.config.poll_interval_seconds)
        raise RuntimeError(
            f"❌ webapp did not become ready within "
            f"{self.config.startup_timeout_seconds}s"
        )
