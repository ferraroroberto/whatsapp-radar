"""Sidecar control: see the WhatsApp connection state, relaunch it, re-pair.

The phone-first counterpart to the CLI preflight. The WhatsApp source sheet in
Settings reads :func:`sidecar_status` for the connection state and, when the
source is down, offers a one-tap relaunch (:func:`start_sidecar`) and — when a
fresh QR is needed — serves the pairing image (:func:`sidecar_qr`) so a
non-technical household member can re-link a device from their phone without
ever touching a terminal.

All routes sit under ``/api`` and are covered by the bearer-token middleware
(loopback bypasses). The QR is a local file under the ignored buffer dir; it is
served no-cache because it rotates on each pairing refresh, and never committed.
The sidecar stays read-only — relaunching the Node process is lifecycle control,
not a WhatsApp write.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app.webapp.routers._helpers import buffer_dir
from src.connector import sidecar
from src.safe_files.safe_redact import redact

router = APIRouter()


@router.get("/api/sidecar/status")
async def sidecar_status(request: Request) -> dict[str, Any]:
    """Coarse lifecycle state of the WhatsApp sidecar, derived from its heartbeat.

    Never raises: a missing/stale sidecar is itself a valid state the UI renders.
    """
    return sidecar.sidecar_state(buffer_dir(request)).to_dict()


@router.post("/api/sidecar/start")
async def start_sidecar(request: Request) -> dict[str, Any]:
    """(Re)launch the sidecar if it isn't already live; return the resulting state.

    Non-blocking: it spawns the process (or no-ops if one is already running) and
    returns immediately so the UI can poll ``/api/sidecar/status`` while the
    session links. A missing Node runtime / uninstalled deps surface as 503 with
    an actionable message rather than a generic 500.
    """
    buf_dir = buffer_dir(request)
    try:
        result = sidecar.launch_sidecar(buf_dir)
    except sidecar.SidecarLaunchError as exc:
        raise HTTPException(status_code=503, detail=redact(exc)) from exc
    result["state"] = sidecar.sidecar_state(buf_dir).to_dict()
    return result


@router.get("/api/sidecar/qr")
async def sidecar_qr(request: Request) -> FileResponse:
    """Serve the current pairing QR PNG (no-cache), or 404 when none is pending."""
    qr_path = buffer_dir(request) / "qr.png"
    if not qr_path.is_file():
        raise HTTPException(status_code=404, detail="no pairing QR available")
    return FileResponse(
        qr_path,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )
