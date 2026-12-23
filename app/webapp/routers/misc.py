"""Catch-all routes: index, healthz, version, remote-access state."""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.webapp.routers._helpers import STATIC_DIR
from src import remote_bind
from src.files.paths import PROJECT_ROOT
from src.js_bundle import BUNDLE_DIR, JsBundleHost, expand_preloads
from src.no_window import NO_WINDOW
from src.web.static_versioning import (
    IMMUTABLE_CACHE_CONTROL,
    inline_index_partials,
    rewrite_index_html,
)
from src.web.webapp_config import BIND_STATE_UNKNOWN, started_bind_state

_log = logging.getLogger(__name__)

router = APIRouter()


def _resolve_git_sha() -> str:
    """Short git SHA, captured once at module import.

    Falls back to ``"unknown"`` if git isn't on PATH or this isn't a repo. The
    pythonw tray has no console, so ``CREATE_NO_WINDOW`` keeps a stray cmd from
    flashing and ``stdin=DEVNULL`` avoids the invalid-handle trap.
    """
    cmd = ["git", "-C", str(PROJECT_ROOT), "rev-parse", "--short", "HEAD"]
    kwargs: dict[str, Any] = dict(
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=5,
        check=False,
        creationflags=NO_WINDOW,
    )
    try:
        result = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("⚠️ /api/version: git rev-parse raised %s: %s", type(exc).__name__, exc)
        return "unknown"
    sha = (result.stdout or "").strip()
    if not sha:
        _log.warning(
            "⚠️ /api/version: git rev-parse exit=%s stderr=%r",
            result.returncode,
            (result.stderr or "").strip(),
        )
        return "unknown"
    return sha


_GIT_SHA = _resolve_git_sha()

#: ``off`` serves the module graph module by module (the unit suite sets it, so no test
#: spawns a Node build); any other value, or none, bundles at start.
JS_BUNDLE_ENV = "WR_JS_BUNDLE"
#: The module the shell loads; its static import graph is what gets bundled.
SHELL_ENTRY = "main.js"


def build_js_bundle_host(cache_parent: Path, fleet_hash: str) -> JsBundleHost | None:
    """The ES-module bundle host for this process, or ``None`` when switched off.

    The build cache sits beside the database, so an instance on ``WR_DB_PATH`` (a test
    or a linked worktree) never writes into the everyday runtime-data folder.
    """
    if os.environ.get(JS_BUNDLE_ENV, "").strip().lower() == "off":
        _log.info("ℹ️ %s=off: the ES modules are served separately", JS_BUNDLE_ENV)
        return None
    return JsBundleHost(STATIC_DIR, cache_parent / BUNDLE_DIR, fleet_hash, entry=SHELL_ENTRY)


def _rendered_shell(request: Request, source: str) -> str:
    """``source`` with its modulepreload markers expanded and, once built, its entry on the bundle.

    Expanded once per (page text, bundle), unstamped: without a bundle the expansion
    reads every module on disk, which is no work to repeat on each page load.
    """
    host: JsBundleHost | None = getattr(request.app.state, "js_bundle", None)
    bundle = host.bundle if host is not None else None
    key = (hashlib.sha256(source.encode("utf-8")).digest(), id(bundle))
    cached = getattr(request.app.state, "shell_cache", None)
    if cached is not None and cached[0] == key:
        return str(cached[1])
    html = host.render_shell(source) if host is not None else expand_preloads(source, STATIC_DIR)
    request.app.state.shell_cache = (key, html)
    return html  # type: ignore[no-any-return]


def _entry_etag(stamped: str, asset_hashes: dict[str, str]) -> str:
    """Weak validator over the build fingerprint, not just the served body.

    The stamped HTML names only the directly referenced assets, so a changed
    nested module can leave it byte-identical; folding in the git sha and every
    asset hash keeps a 304 from vouching for an out-of-date build. Weak because
    the wire bytes vary with ``Content-Encoding``.
    """
    digest = hashlib.sha256()
    digest.update(_GIT_SHA.encode("utf-8"))
    for name in sorted(asset_hashes):
        digest.update(f"\n{name}:{asset_hashes[name]}".encode())
    digest.update(b"\n")
    digest.update(stamped.encode("utf-8"))
    return f'W/"{digest.hexdigest()[:16]}"'


def _if_none_match_hits(header: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison: ``*`` matches, and ``W/`` is ignored on both sides."""
    if not header:
        return False
    wanted = etag.removeprefix("W/")
    return any(
        candidate in ("*", wanted)
        for candidate in (part.strip().removeprefix("W/") for part in header.split(","))
    )


@router.get("/")
async def index(request: Request) -> Response:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=500, detail="index.html missing")
    asset_hashes = getattr(request.app.state, "asset_hashes", {}) or {}
    body = inline_index_partials(index_path.read_text(encoding="utf-8"), STATIC_DIR)
    stamped = rewrite_index_html(_rendered_shell(request, body), asset_hashes)
    etag = _entry_etag(stamped, asset_hashes)
    # Force Safari (iPhone PWA especially) to revalidate the HTML on every load
    # so a stale cached index can't keep pointing at a `?v=<old hash>` script;
    # the ETag lets that revalidation answer 304 instead of re-sending the body.
    headers = {"Cache-Control": "no-cache, must-revalidate", "ETag": etag}
    if _if_none_match_hits(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return HTMLResponse(content=stamped, headers=headers)


@router.get(f"/static/{BUNDLE_DIR}/{{name}}", include_in_schema=False)
async def js_bundle_file(request: Request, name: str) -> Response:
    """One built bundle file; 404 until the background build lands, or for good without Node."""
    host: JsBundleHost | None = getattr(request.app.state, "js_bundle", None)
    hit = host.file(name) if host is not None else None
    if hit is None:
        return Response(status_code=404)
    body, media_type = hit
    return Response(body, media_type=media_type, headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL})


UNKNOWN_BIND_HINT = "Started outside the launcher, so its remote-access state is not reported."


@router.get("/api/remote-access")
async def remote_access() -> dict[str, str]:
    """The bind rule's state this process started on, and the one line Settings shows for it."""
    state = started_bind_state()
    hint = UNKNOWN_BIND_HINT if state == BIND_STATE_UNKNOWN else remote_bind.hint(state)
    return {"state": state, "hint": hint}
