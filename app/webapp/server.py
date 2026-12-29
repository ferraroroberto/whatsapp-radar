"""FastAPI webapp — phone-first admin hub for WhatsApp Radar.

Routes (split across ``app/webapp/routers/``, one module per area):

    GET  /                          → static/index.html              (misc)
    GET  /static/{file}             → CSS / JS / icons               (static mount)
    GET  /healthz                   → liveness probe                 (misc)
    GET  /api/version               → git sha + asset hash           (misc)
    POST /api/login                 → swap password for token        (auth)
    /api/webauthn/*                 → passkey ceremonies             (webauthn)
    GET  /api/dashboard             → read-only metrics              (dashboard)
    GET  /api/schema                → the databases' structure     (data_structure)
    /api/chats[...]                 → list / history / status / alias / link (chats)
    /api/messages/{id}/...          → audio, summarize, task-export  (chats)
    /api/tts/*                      → TTS health + speak             (chats)
    GET/POST /api/config            → prompt + safe settings         (config)
    /api/execution/*                → run pipeline pieces + run log  (execution)
    GET/POST /api/family            → family-check rules + traffic   (family)
    /api/audit/*                    → per-run trace drill-down       (audit)
    /api/sidecar/*                  → WhatsApp connection state/QR   (sidecar)

The app is a single tabbed SPA with four tabs — Home, Activity, Inbox (the
messages), Family; Settings is a modal, not a tab, and follow-ups are
Telegram-only. The sidecar routes back the WhatsApp source sheet's relaunch /
re-pair affordances in Settings.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from app.webapp import runs
from app.webapp.middleware import (
    BearerTokenMiddleware,
    SecurityHeadersMiddleware,
    require_authenticated,
)
from app.webapp.pools import HOT_POLL, run_in
from app.webapp.routers import (
    audit,
    auth,
    chats,
    dashboard,
    data_structure,
    execution,
    family,
    misc,
    sidecar,
    webauthn,
)
from app.webapp.routers import config as config_router
from app.webapp.routers._helpers import STATIC_DIR
from src import remote_bind
from src.build_info import build_identity
from src.compression import StreamSafeGZipMiddleware
from src.config import load_config
from src.db import store
from src.google_access import google_connections
from src.google_connection_routes import google_connection_router
from src.health_routes import health_router
from src.logging_setup import configure_file_logging
from src.request_timing import RequestTimingMiddleware, default_executor
from src.runtime_data import runtime_data_dir, runtime_db_path
from src.security_routes import security_router
from src.self_restart import TRAY_RESTART, RestartTarget, restart_router
from src.usage_log import usage_router
from src.web.static_versioning import (
    IMMUTABLE_CACHE_CONTROL,
    asset_hash_for,
    compute_asset_hashes,
    fleet_hash_of,
    rewrite_js_imports,
)
from src.web.webapp_config import load_webapp_config, started_bind_state, update_webapp_config
from src.web.webauthn_gate import WebAuthnGate

_log = logging.getLogger(__name__)

_DAY_CACHE = "public, max-age=86400"
_HASHED_SUFFIXES = {".js", ".css"}
_DAY_CACHE_SUFFIXES = {".webmanifest", ".png", ".ico"}

# `off` skips the once-per-start update check, which fetches (and, with auto-update on,
# pulls) the checkout: the unit suite and the e2e instance boot apps that must never do either.
STARTUP_UPDATE_ENV = "WR_STARTUP_UPDATE"


# This process's build identity, captured once at module load.
_BUILD_IDENTITY = build_identity()


# static-mount-exempt: this repo's own static mount; moving it to static_mount.py is its own change
class _VersionedStatic(StaticFiles):
    """Static mount that stamps Cache-Control + rewrites JS imports.

    JS files get their relative ``import`` specifiers (including subdirectory
    and ``../`` imports) rewritten to carry a ``?v=<hash>`` query at serve
    time. Hashed assets (any subdirectory, including ``_vendored/``) get a
    year-long immutable cache; icons and manifest get a day.
    """

    def __init__(self, *, directory: str, asset_hashes: dict[str, str]) -> None:
        super().__init__(directory=directory)
        self._asset_hashes = asset_hashes
        self._static_dir = Path(directory)

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        path = Path(full_path)
        suffix = path.suffix.lower()

        if suffix == ".js":
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                return super().file_response(full_path, stat_result, scope, status_code)
            try:
                rel_parent = path.resolve().relative_to(self._static_dir.resolve()).parent
            except ValueError:
                rel_parent = Path(".")
            from_dir = "" if rel_parent == Path(".") else rel_parent.as_posix()
            rewritten = rewrite_js_imports(body, self._asset_hashes, from_dir)
            media_type, _ = mimetypes.guess_type(str(path))
            return Response(
                content=rewritten,
                status_code=status_code,
                media_type=media_type or "text/javascript",
                headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL},
            )

        response = super().file_response(full_path, stat_result, scope, status_code)
        if suffix in _HASHED_SUFFIXES:
            response.headers["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
        elif suffix in _DAY_CACHE_SUFFIXES:
            response.headers["Cache-Control"] = _DAY_CACHE
        return response


async def _warm_runs_listing() -> None:
    """Fill the run-listing cache in the background so startup never waits on the disk.

    Best-effort: a failure only means the first request pays the read itself.
    """
    started = time.perf_counter()
    try:
        await run_in(HOT_POLL, runs.list_runs, runs.RETENTION_PER_KIND)
    except OSError as exc:
        _log.warning(f"⚠️ run-listing warm-up failed: {exc}")
        return
    _log.info(f"ℹ️ run listing warmed in {(time.perf_counter() - started) * 1000:.0f} ms")


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Sweep any pre-existing backlog once at startup — post-run pruning
    # only fires as new runs finish, so a directory grown during downtime
    # needs one catch-up pass. Best-effort: a prune failure
    # must never block startup.
    try:
        runs.prune_runs()
    except OSError as exc:
        _log.warning(f"⚠️ startup run-prune failed: {exc}")
    # Runs a restart or kill left at `running` can never finish, so reconcile them.
    # Best-effort for the same reason as the prune above.
    try:
        conn = store.connect(Path(app.state.db_path))
        try:
            store.reconcile_stale_runs(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _log.warning(f"⚠️ startup stale-run reconcile failed: {exc}")
    # The first Activity-tab read otherwise pays for every run.json on disk, which
    # on a cold file cache took ~3 s; reading them here makes it a stat-only pass.
    app.state.runs_warm_task = asyncio.create_task(_warm_runs_listing())
    # Background thread: a cold build downloads esbuild, so start-up never waits on it.
    if app.state.js_bundle is not None:
        app.state.js_bundle.start()
    # Work still sent to the loop's default pool (Starlette's sync routes and file
    # responses) is timed too, so a request's Server-Timing names every pool it used.
    asyncio.get_running_loop().set_default_executor(default_executor())
    # The once-per-start update check starts here and nowhere else: whether the framework
    # fires a router's startup handlers beside a custom lifespan depends on its version,
    # and a check that silently never starts reads `not-started` for the process's life.
    if os.environ.get(STARTUP_UPDATE_ENV, "on").strip().lower() != "off":
        for handler in app.state.update_check_handlers:
            handler()
    yield
    probe = getattr(app.state, "source_probe", None)
    if probe is not None:
        probe.close()


def _mount_restart(app: FastAPI) -> None:
    """Mount the build readout's restart sheet and the startup update check.

    The sheet runs this repo's own `tray.bat --restart`, behind the same bearer gate as
    every other /api write.
    """
    restart = restart_router(
        targets=[RestartTarget("app", "Restart app", TRAY_RESTART)],
        # term-app-exempt: this app's fixed identifier
        status_dir=runtime_data_dir("whatsapp-radar") / "restart",
        guard=require_authenticated,
        startup_target="app",
    )
    # `_lifespan` runs the router's startup handlers itself (the update check), so the
    # router keeps none for the framework to fire a second time or, switched off, at all.
    app.state.update_check_handlers = tuple(restart.on_startup)
    restart.on_startup.clear()
    app.include_router(restart)


def _mount_security(app: FastAPI) -> None:
    """Mount the Settings Password row's route behind the same bearer gate as every /api write.

    A new password applies to sign-in at once. What a restart changes is the bind: an app
    that started on this PC only for want of a password (``src/remote_bind.py``) opens to
    the phone on the next start, so the save answers ``restart_needed``. A password with no
    bearer token would leave sign-in answering 503, so the route makes the token with the
    password and updates the running config.
    """

    def store_token(token: str) -> None:
        update_webapp_config(auth_token=token)
        app.state.webapp_config.auth_token = token

    app.include_router(security_router(
        guard=require_authenticated,
        restart_needed=lambda: started_bind_state() == remote_bind.STATE_NO_PASSWORD,
        legacy=lambda: app.state.webapp_config.auth_password,
        read_access_token=lambda: app.state.webapp_config.auth_token,
        store_access_token=store_token,
    ))


def create_app() -> FastAPI:
    webapp_cfg = load_webapp_config()

    configure_file_logging("webapp")
    auth.ensure_log_handler()

    app = FastAPI(title="WhatsApp Radar", version="0.1.0", lifespan=_lifespan)

    app.add_middleware(
        BearerTokenMiddleware,
        get_token=lambda: getattr(app.state.webapp_config, "auth_token", ""),
    )

    app.state.webapp_config = webapp_cfg
    app.state.webauthn_gate = WebAuthnGate()
    app.state.login_lockout = auth.build_login_lockout()
    # Resolved once; the dashboard router reads it (tests override app.state.db_path).
    _cfg = load_config()
    app.state.db_path = _cfg.db_path
    # The sidecar router reads the buffer dir from here (tests override it).
    app.state.linked_device_dir = _cfg.linked_device_dir
    # The usage log writes this file and Settings > Data structure reads its structure.
    app.state.usage_db_path = runtime_db_path(
        # term-app-exempt: this app's fixed identifier
        "whatsapp-radar", "usage.sqlite3", env_var="WR_USAGE_DB_PATH", create=True
    )

    asset_hashes = compute_asset_hashes(STATIC_DIR)
    app.state.asset_hashes = asset_hashes
    app.state.asset_fleet_hash = fleet_hash_of(asset_hashes)
    if asset_hashes:
        _log.info(
            "ℹ️ Static assets stamped at fleet hash %s (%d files)",
            app.state.asset_fleet_hash,
            len(asset_hashes),
        )

    app.state.js_bundle = misc.build_js_bundle_host(
        Path(app.state.db_path).parent, app.state.asset_fleet_hash
    )
    app.state.shell_cache = None
    # Ahead of the /static mount, which would answer `/static/js-bundle/…` with a 404.
    app.include_router(misc.router)

    if STATIC_DIR.exists():
        app.mount(
            "/static",
            _VersionedStatic(directory=str(STATIC_DIR), asset_hashes=asset_hashes),
            name="static",
        )

    # The fleet's standard liveness and build identity routes (vendored).
    app.include_router(health_router(
        service="whatsapp-radar",  # term-app-exempt: this app's fixed identifier
        identity=_BUILD_IDENTITY,
        extra={"asset_hash": asset_hash_for(asset_hashes, "styles/styles.css") or ""},
    ))
    app.include_router(auth.router)
    app.include_router(webauthn.router)
    app.include_router(dashboard.router)
    app.include_router(data_structure.router)
    app.include_router(chats.router)
    app.include_router(config_router.router)
    app.include_router(execution.router)
    app.include_router(family.router)
    app.include_router(audit.router)
    app.include_router(sidecar.router)
    # Local-only view/tap log. No `dependencies`: BearerTokenMiddleware above
    # already gates every /api path, loopback bypass included.
    app.include_router(usage_router(app.state.usage_db_path))
    _mount_restart(app)
    _mount_security(app)

    # The state of each Google grant for Settings: no token or path leaves the process.
    app.include_router(
        google_connection_router(google_connections(_cfg), guard=require_authenticated)
    )

    # Outside the bearer gate, so its 401 and 403 answers carry the headers too.
    app.add_middleware(SecurityHeadersMiddleware)
    # Every /api request gets a Server-Timing header and a log line when it is slow.
    app.add_middleware(RequestTimingMiddleware)
    # Added last so it is the outermost layer: a 401 or 304 passes through unchanged.
    # No bypass paths: the one stream (/api/tts/speak) is audio/L16, skipped by type.
    app.add_middleware(StreamSafeGZipMiddleware, bypass_paths=())

    return app


# Module-level app for `uvicorn app.webapp.server:app`.
app = create_app()
