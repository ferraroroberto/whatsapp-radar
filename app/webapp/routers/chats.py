"""Chats tab: chat selection, history overlay, monitor/ignore toggle.

Listing and history are read-only SELECTs over the local store. The only writes
are status changes, which go through ``store.set_chat_status`` — and marking a
chat *monitored* also baselines its review cursor (``store.baseline_cursor``) so
the first review classifies only *new* messages, never months of backlog.
"""

from __future__ import annotations

import functools
import logging
import shutil
import sqlite3
import subprocess
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from app.webapp.pools import ON_DEMAND, run_in
from app.webapp.routers._helpers import (
    buffer_dir,
    get_conn,
    hub_base_url,
    short_lived_conn,
    task_os_config,
    tts_profiles,
)
from src.analysis import summarize as summarize_client
from src.analysis.classify.tripwire import scan_tripwire
from src.config import load_config
from src.db import store
from src.hub import hub_client, speech_profile, tts_client
from src.no_window import NO_WINDOW
from src.task_os import client as task_os_client
from src.web.webapp_config import WebappConfig

logger = logging.getLogger(__name__)

router = APIRouter()

# Minimum characters of message text before a summary is worth a hub call. Mirrors
# the frontend's SUMMARIZE_MIN_CHARS in chats.js (the button only shows past this);
# the backend re-checks so a hand-crafted request can't burn a hub call on a one-liner.
_SUMMARIZE_MIN_CHARS = 280

# Audio content types by extension for the playback endpoint. WhatsApp voice
# notes arrive as OGG/Opus; WAV appears only if a note was transcoded in place.
_AUDIO_MEDIA_TYPES = {".ogg": "audio/ogg", ".opus": "audio/ogg", ".wav": "audio/wav"}


def _transcode_to_mp3(src: Path) -> bytes:
    """Transcode an audio file to mono 24 kHz MP3 bytes via ffmpeg.

    WhatsApp voice notes are OGG/Opus, which iOS Safari's ``<audio>`` element can't
    play; MP3 plays on every target browser. Raises ``FileNotFoundError`` when
    ffmpeg isn't on PATH, ``subprocess.CalledProcessError`` on a transcode error and
    ``subprocess.TimeoutExpired`` when ffmpeg outlives its bound, all of which the
    endpoint catches to fall back to the original bytes.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise FileNotFoundError("ffmpeg not on PATH")
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "24000", "-b:a", "64k", "-f", "mp3", "pipe:1"],
        capture_output=True, check=True, creationflags=NO_WINDOW,
        timeout=_FFMPEG_MP3_TIMEOUT_SECONDS,
    )
    return proc.stdout

_VALID_STATUSES = {"discovered", "monitored", "ignored"}
# One voice note is seconds to a few minutes of audio and ffmpeg encodes it in a
# fraction of that; a minute is far past a healthy run and still answers the player.
_FFMPEG_MP3_TIMEOUT_SECONDS = 60
_HISTORY_MAX = 200
_ALIAS_MAX = 100


class StatusUpdate(BaseModel):
    status: str


class AliasUpdate(BaseModel):
    # An empty/whitespace value clears the alias (falls back to the derived name).
    alias: str | None = None


class LinkUpdate(BaseModel):
    # The canonical (top-level) chat this chat should be folded into as a child.
    parent_id: int


class SpeechRequest(BaseModel):
    # The message whose stored summary should be read aloud. The voice
    # profile is resolved server-side from the message's own context — the
    # client never picks text or a voice.
    message_id: int
    speed: float | None = None


@router.get("/api/chats")
async def list_chats(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    rows = store.chats_overview(conn)
    return {
        "chats": [
            {
                "id": int(row["id"]),
                "source": row["source"],
                "source_chat_id": row["source_chat_id"],
                "name": row["display_name"],
                "alias": row["alias"],
                "type": row["chat_type"],
                "status": row["status"],
                "count": int(row["message_count"]),
                "last_message_at": row["last_message_at"],
                "last_message_text": row["last_message_text"],
                # The parent link: present (non-null) on a child chat the
                # operator has folded into another. The frontend hides children
                # from the list and nests them under their parent.
                "parent_chat_id": row["parent_chat_id"],
            }
            for row in rows
        ]
    }


@router.get("/api/chats/tripwire")
async def tripwire_candidates(
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Recent Stage-1 matches from discovered chats; never invokes Stage 2."""
    config = load_config().tripwire
    result = scan_tripwire(conn, config)
    return {
        "window_days": config.window_days,
        "scanned_messages": result.scanned_messages,
        "truncated": result.truncated,
        "hits": [
            {
                "id": hit.chat_id,
                "source": hit.source,
                "name": hit.display_name,
                "last_message_at": hit.latest_message_at,
                "matched_messages": hit.matched_messages,
                "roots": list(hit.roots),
                "buckets": list(hit.buckets),
            }
            for hit in result.hits
        ],
    }


@router.post("/api/chats/{chat_id}/tripwire-dismiss")
async def dismiss_tripwire(
    chat_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Set a Worth a look hit aside until the chat has a newer matching message."""
    if store.get_chat(conn, chat_id) is None:
        raise HTTPException(status_code=404, detail="chat not found")
    dismissed_at = datetime.now(UTC).isoformat(timespec="seconds")
    store.dismiss_tripwire_chat(conn, chat_id, dismissed_at)
    return {"id": chat_id, "dismissed_at": dismissed_at}


@router.get("/api/chats/{chat_id}/history")
async def chat_history(
    chat_id: int,
    limit: int = 30,
    before_ts: str | None = None,
    before_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    limit = max(1, min(limit, _HISTORY_MAX))
    chat = store.get_chat(conn, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="chat not found")
    # A parent's history is the time-ordered merge of itself and its linked
    # children; for a standalone or child chat this is just its own messages.
    member_ids = store.family_member_ids(conn, chat_id)
    multi = len(member_ids) > 1
    # Per-origin labels so each message in a merged family stays attributable.
    origin: dict[int, str] = {}
    if multi:
        for mid in member_ids:
            row = store.get_chat(conn, mid)
            if row is not None:
                origin[mid] = row["alias"] or row["display_name"]
    messages, has_more = store.recent_messages_family(
        conn, member_ids, limit=limit, before_ts=before_ts, before_id=before_id
    )
    source_by_chat = {
        mid: str(row["source"])
        for mid in member_ids
        if (row := store.get_chat(conn, mid)) is not None
    }

    def email_meta(message: Any) -> dict[str, Any]:
        if source_by_chat.get(message.chat_id) != "gmail":
            return {}
        headers = message.raw.get("headers") or {}
        subject = headers.get("Subject") or headers.get("subject")
        return {
            "subject": str(subject or "(no subject)"),
            "thread_id": message.raw.get("thread_id"),
        }

    return {
        "chat_id": chat_id,
        "source": chat["source"],
        "name": chat["display_name"],
        "alias": chat["alias"],
        "has_more": has_more,
        "messages": [
            {
                "id": m.id,
                "ts": m.message_timestamp,
                "sender": m.sender_label,
                "text": m.text,
                "type": m.message_type,
                "source": source_by_chat.get(m.chat_id, str(chat["source"])),
                # A summary already generated for this message, so a
                # reopened overlay can render it without re-dialling the hub.
                "summary": m.summary,
                # When this message was sent to task-os's Inbox; null
                # until the operator taps Send to Task-OS.
                "task_exported_at": m.task_exported_at,
                # Voice-note transcription state so the UI can mark a voice
                # note and label it when it isn't (yet) transcribed.
                "transcription_status": m.transcription_status,
                # True when this voice note still has retained audio on disk, so
                # the overlay can offer a play control wired to the audio endpoint.
                # False once the audio is swept past the retention window.
                "has_audio": m.message_type == "voice" and m.media_path is not None,
                # Only on a merged family view (>1 member); absent for a lone chat.
                **({"origin": origin.get(m.chat_id)} if multi else {}),
                **email_meta(m),
            }
            for m in messages
        ],
    }


@router.post("/api/chats/{chat_id}/status")
async def set_status(
    chat_id: int,
    payload: StatusUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if payload.status not in _VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"invalid status {payload.status!r} (expected one of {sorted(_VALID_STATUSES)})",
        )
    if store.get_chat(conn, chat_id) is None:
        raise HTTPException(status_code=404, detail="chat not found")
    store.set_chat_status(conn, chat_id, payload.status)
    # Baselining only happens the first time a chat is monitored (no-op if it
    # already has a cursor or no messages), so re-monitoring never re-baselines.
    baselined = (
        store.baseline_cursor(conn, chat_id) if payload.status == "monitored" else False
    )
    return {"id": chat_id, "status": payload.status, "baselined": baselined}


@router.post("/api/chats/{chat_id}/alias")
async def set_alias(
    chat_id: int,
    payload: AliasUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    cleaned = (payload.alias or "").strip()[:_ALIAS_MAX] or None
    if store.get_chat(conn, chat_id) is None:
        raise HTTPException(status_code=404, detail="chat not found")
    store.set_chat_alias(conn, chat_id, cleaned)
    return {"id": chat_id, "alias": cleaned}


@router.post("/api/chats/{chat_id}/link")
async def link_chat(
    chat_id: int,
    payload: LinkUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Link ``chat_id`` as a child of ``payload.parent_id`` (also re-parents).

    The link is keyed on the child. Returns 404 if either chat is missing and 400
    if the link would break the depth-1 rules (self-link, linking under a child,
    or linking a chat that already has children).
    """
    if store.get_chat(conn, chat_id) is None:
        raise HTTPException(status_code=404, detail="chat not found")
    if store.get_chat(conn, payload.parent_id) is None:
        raise HTTPException(status_code=404, detail="parent chat not found")
    try:
        store.link_chats(conn, chat_id, payload.parent_id)
    except store.LinkError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": chat_id, "parent_id": payload.parent_id}


@router.post("/api/chats/{chat_id}/unlink")
async def unlink_chat(
    chat_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    """Remove ``chat_id``'s parent link, restoring it as an independent chat.

    Used both to detach a child and to unlink one child from a parent's overlay
    (the call targets the child either way). No message data or cursor is touched.
    """
    if store.get_chat(conn, chat_id) is None:
        raise HTTPException(status_code=404, detail="chat not found")
    unlinked = store.unlink_chat(conn, chat_id)
    return {"id": chat_id, "unlinked": unlinked}


@router.get("/api/messages/{message_id}/audio")
async def message_audio(
    request: Request,
    message_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    """Stream a voice note's retained audio for playback in the Chats overlay.

    Read-only and gated by the same bearer-token middleware as the rest of the API
    (the player fetches it with the ``Authorization`` header and plays a blob; loopback bypasses).
    404s cleanly when the message has no retained audio — not a voice note, audio
    never downloaded, or swept past the retention window. The served path is
    confined to the linked-device buffer dir: a ``media_path`` that resolves outside
    it (traversal) is refused.

    WhatsApp voice notes are OGG/Opus, which iOS Safari can't play in an ``<audio>``
    element, so anything non-WAV is transcoded to MP3 on the fly for universal
    playback. If ffmpeg is unavailable or fails, the original file is served as a
    fallback (still plays on Chrome/Android/desktop). WAV is passed through with
    Range support so the player can seek.
    """
    media_path = store.voice_audio_path(conn, message_id)
    if not media_path:
        raise HTTPException(status_code=404, detail="no audio for this message")

    base = buffer_dir(request).resolve()
    target = (base / media_path).resolve()
    if not target.is_relative_to(base):
        raise HTTPException(status_code=404, detail="no audio for this message")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="audio file not found")

    suffix = target.suffix.lower()
    if suffix == ".wav":
        return FileResponse(target, media_type="audio/wav")
    try:
        mp3 = await run_in(ON_DEMAND, _transcode_to_mp3, target)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        logger.warning("⚠️ audio transcode failed for message %s: %s", message_id, exc)
        media_type = _AUDIO_MEDIA_TYPES.get(suffix, "application/octet-stream")
        return FileResponse(target, media_type=media_type)
    return Response(content=mp3, media_type="audio/mpeg")


@router.post("/api/messages/{message_id}/summarize")
async def summarize_message(request: Request, message_id: int) -> dict[str, Any]:
    """Summarize one long message's text on demand via the hub's Haiku.

    Read-through: the first successful summarization persists to
    ``messages.summary``, so a re-tap, a reopened overlay, or a process restart
    returns the exact stored text without dialling the hub again. The stored
    summary is cleared automatically if the message's underlying text is later
    replaced (voice-note retranscription — see ``store.mark_transcription``), so
    a retranscribed note can never surface a stale summary.

    404 when the message is missing or has no text (e.g. an untranscribed voice
    note); 400 when the text is too short to be worth a hub call and none is
    already stored; the hub's own status (503 unreachable / upstream error / 502
    empty) is surfaced verbatim.
    """
    with short_lived_conn(request) as conn:
        ctx = store.message_summary_context(conn, message_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="no text for this message")
    text, _sender_label, existing_summary = ctx
    if existing_summary is not None:
        return {"message_id": message_id, "summary": existing_summary}
    if len(text) < _SUMMARIZE_MIN_CHARS:
        raise HTTPException(status_code=400, detail="message is too short to summarize")

    # Injectable so the offline suite never dials the hub; production uses the
    # real hub-backed client bound to the configured :8000 base.
    summarizer = getattr(request.app.state, "summarizer", None) or functools.partial(
        summarize_client.summarize, model=load_config().hub.summary_model
    )
    base = hub_base_url(request)
    try:
        summary = await run_in(ON_DEMAND, summarizer, base, text)
    except summarize_client.SummarizeError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    with short_lived_conn(request) as conn:
        store.set_message_summary(conn, message_id, summary)
    return {"message_id": message_id, "summary": summary}


@router.post("/api/messages/{message_id}/task-export")
async def export_message_task(request: Request, message_id: int) -> dict[str, Any]:
    """Send one message to task-os's Inbox as a task.

    Read-through and idempotent client-side: once a message is exported, the
    timestamp persists on ``messages.task_exported_at`` and a re-tap returns it
    without posting again — task-os's own ``POST /api/tasks`` doesn't dedupe
    on ``external_id``, so this repo is what actually protects a
    retry from creating a duplicate Inbox task.

    404 when the message is missing or has no text (e.g. an untranscribed voice
    note); 400 when task-os export isn't configured (disabled, or no bearer
    token); task-os's own status is surfaced verbatim otherwise.
    """
    with short_lived_conn(request) as conn:
        ctx = store.message_task_export_context(conn, message_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="no text for this message")
    if ctx.task_exported_at is not None:
        return {"message_id": message_id, "exported_at": ctx.task_exported_at}

    # Injectable so the offline suite never dials task-os; production uses the
    # real task-os-backed client bound to the configured :8448 base.
    exporter = (
        getattr(request.app.state, "task_os_exporter", None) or task_os_client.export_message
    )
    config = task_os_config(request)
    try:
        await run_in(ON_DEMAND, exporter, config, ctx)
    except task_os_client.TaskOsError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    with short_lived_conn(request) as conn:
        exported_at = store.set_task_exported(conn, message_id)
    return {"message_id": message_id, "exported_at": exported_at}


@router.get("/api/tts/health")
async def tts_health(request: Request) -> dict[str, bool]:
    """Report whether the hub is reachable for manual summary playback."""
    probe = getattr(request.app.state, "tts_health", None) or tts_client.health
    try:
        available = await run_in(ON_DEMAND, probe, hub_base_url(request))
    except tts_client.TtsError as exc:
        logger.info("ℹ️ summary TTS health probe unavailable: %s", exc)
        return {"available": False}
    return {"available": bool(available)}


async def _open_speech_stream(
    base: str, payload: dict[str, Any], profile_key: str
) -> tuple[httpx.AsyncClient, AbstractAsyncContextManager[httpx.Response], httpx.Response]:
    """Open the hub's PCM stream for ``payload``; the caller closes what it returns.

    503 when the hub does not serve the model or the voice's own backend is down,
    502 for any other failure, with nothing left open.
    """
    skip = await run_in(ON_DEMAND, hub_client.unserved, base, hub_client.SPEAK, payload["model"])
    if skip:
        raise HTTPException(status_code=503, detail=skip)
    upstream_url = tts_client.speech_url(base)
    # No read timeout: the PCM stream stays open for as long as the summary plays.
    client = httpx.AsyncClient(timeout=None)  # noqa: S113
    # security-exempt: the URL is the owner-configured local hub base plus a fixed speech path;
    # no request data reaches it.
    stream_cm = client.stream(
        "POST", upstream_url, json=payload,
        headers=hub_client.client_id_headers(hub_client.SPEAK),
    )
    try:
        upstream = await stream_cm.__aenter__()
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning("⚠️ summary TTS upstream connection failed: %s", exc)
        raise HTTPException(
            status_code=502, detail="text-to-speech service is unavailable"
        ) from exc
    if upstream.status_code >= 400:
        body = await upstream.aread()
        await stream_cm.__aexit__(None, None, None)
        await client.aclose()
        detail = body.decode("utf-8", errors="replace")[:300] if body else ""
        logger.warning(
            "⚠️ summary TTS upstream returned HTTP %s for profile %s: %s",
            upstream.status_code, profile_key, detail,
        )
        if upstream.status_code == 503:
            # The resolved voice's own backend (e.g. kokoro-tts not yet loaded)
            # is unavailable — distinct from the hub itself being unreachable.
            raise HTTPException(
                status_code=503,
                detail=detail or f"the {profile_key} voice is currently unavailable",
            )
        raise HTTPException(status_code=502, detail="text-to-speech request failed")
    return client, stream_cm, upstream


@router.post("/api/tts/speak")
async def tts_speak(request: Request, speech: SpeechRequest) -> StreamingResponse:
    """Proxy one message's stored summary to the hub as a headerless PCM16 stream.

    The voice profile is resolved server-side from the message's own context —
    never the client: language is detected deterministically from the
    *original* message text (not the summary), and gender comes from the
    sender's configured voice preference (an explicit per-sender mapping in
    the gitignored webapp config, else the configured default). The existing
    bearer middleware gates this route like every other ``/api`` endpoint.
    Audio stays ephemeral: the bytes are forwarded as they arrive and are
    never written to disk or retained by the application.

    404 when the message is missing or has no text; 400 when it has not been
    summarized yet (nothing to speak); 503 when the hub does not serve the
    voice's model or its backend is unavailable (distinguished from a general
    hub outage, which surfaces as 502).
    """
    with short_lived_conn(request) as conn:
        ctx = store.message_summary_context(conn, speech.message_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="no text for this message")
    original_text, sender_label, summary = ctx
    if not summary:
        raise HTTPException(
            status_code=400, detail="this message has not been summarized yet"
        )

    wcfg: WebappConfig = request.app.state.webapp_config
    profile_key = speech_profile.resolve_profile_key(
        original_text,
        sender_label,
        sender_voice_genders=wcfg.sender_voice_genders,
        default_gender=wcfg.default_voice_gender,
    )
    profile = tts_profiles(request).get(profile_key)

    payload = tts_client.build_speech_payload(
        summary,
        voice=profile.voice,
        model=profile.model,
        speed=speech.speed,
    )
    client, stream_cm, upstream = await _open_speech_stream(
        hub_base_url(request), payload, profile_key
    )

    sample_rate = upstream.headers.get("x-sample-rate", "24000")

    async def forward() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_bytes():
                if chunk:
                    yield chunk
        except httpx.HTTPError as exc:
            logger.warning("⚠️ summary TTS stream ended early: %s", exc)
        finally:
            await stream_cm.__aexit__(None, None, None)
            await client.aclose()

    return StreamingResponse(
        forward(),
        media_type="audio/L16",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-Sample-Rate": str(sample_rate),
        },
    )
