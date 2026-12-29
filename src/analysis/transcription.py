"""Voice-note transcription via the local-llm-hub audio endpoint.

Between sync and analysis, the scan turns each downloaded voice note into real
text so the existing pipeline — which reads only ``messages.text`` — picks it up
unchanged. The flow per note:

    pending (sidecar downloaded audio)  ->  POST to the hub's Whisper proxy
      -> success: overwrite ``text`` with the transcript, mark 'done', retain audio
      -> failure: mark 'failed' (audio kept) so the next live scan retries

On success the audio is retained for ``transcription.audio_retention_days`` so it
can be played back in the Chats overlay; a sweep at the start of each phase
deletes audio past that window. Set ``audio_retention_days = 0`` for
delete-immediately behaviour. A retained 'done' note never trips the cursor barrier
(which only holds 'pending'/'failed' notes), so retention doesn't change gating.

A never-attempted voice note older than ``transcription.window_days`` is marked
'skipped_old' and never fetched, so a fresh pairing never transcribes a long backlog.
A note that already *failed* (a transient backend outage, not backlog) keeps retrying
on every full sync up to the longer ``transcription.failed_retry_days``, so an outage
that outlasts the transcribe window still recovers; only past that does it give up
(marked 'skipped_old', audio deleted) so sensitive audio isn't kept forever.
Transcription runs
*before* analysis and advances no cursor, so a voice note is never analysed as a
placeholder and the cursor never skips real content. Each note is isolated: one
failing transcription never blocks the rest — nor analysis of the other chats.

Routes through the hub directly (``requests`` -> ``/v1/audio/transcriptions`` on
:8000), the same hub-direct pattern app-launcher uses for its LLM/TTS clients —
no extra dependency and no detour through the voice-transcriber session API.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

from src.config import Config, TranscriptionConfig
from src.db import store
from src.db.transcription_status import (
    TRANSCRIPTION_DONE,
    TRANSCRIPTION_FAILED,
    TRANSCRIPTION_SKIPPED_OLD,
    awaiting_transcript,
)
from src.hub import hub_client
from src.hub.language_detect import detect_language_code
from src.models import StoredMessage
from src.no_window import NO_WINDOW
from src.pooled_http import SESSION as POOLED_SESSION
from src.runs.progress import Progress, emit
from src.safe_files.safe_paths import PathRefused, path_inside

logger = logging.getLogger(__name__)

# Maps ``(audio_path, language)`` to transcript text. Injectable so the scan phase
# is testable with no network; the default implementation hits the hub. ``language``
# is the resolved per-chat hint (``None`` → let the backend auto-detect).
Transcriber = Callable[[Path, str | None], str]

_WS_RUN = re.compile(r"\s+")

# ffmpeg decodes a voice note to WAV far faster than real time; two minutes is well
# past a healthy run for the longest note and keeps a hung child from stalling the scan.
_FFMPEG_WAV_TIMEOUT_SECONDS = 120


class TranscriptionError(Exception):
    """Raised when the hub's audio endpoint is unreachable or returns an error."""


class TranscriptionBackendDown(TranscriptionError):
    """Raised when the whole whisper backend is unreachable, not just one file.

    A transport-level failure (connection refused/timeout to the hub) or a
    502/503/504 gateway error means every *other* pending note will fail for the
    identical reason — as opposed to a per-file error (e.g. a genuinely corrupt
    recording), which stays a plain :class:`TranscriptionError` and is isolated
    on its own. The batch loop in :func:`run_transcription_phase` short-circuits
    on this subtype instead of grinding through the rest of the batch.
    """


class TranscriptionModelNotServed(TranscriptionBackendDown):
    """The hub does not serve the configured model, so no note was sent.

    It ends the batch like a down backend, and the notes stay as they were.
    """


@dataclass
class TranscriptionOutcome:
    """What one transcription phase did, surfaced in the run summary/funnel."""

    done: int = 0
    failed: int = 0
    skipped_old: int = 0
    swept: int = 0  # retained audio files deleted past the retention window
    backend_down: bool = False  # batch short-circuited: backend down or model not served


def _flatten(text: str) -> str:
    """Collapse whitespace runs — whisper-server returns one segment per line."""
    return _WS_RUN.sub(" ", text).strip()


def hold_back_untranscribed(messages: list[StoredMessage]) -> list[StoredMessage]:
    """Trim a live delta to stop *before* the earliest not-yet-transcribed voice note.

    A voice note still awaiting transcription ('pending') or whose transcription
    errored this run but whose audio is still on disk ('failed' + ``media_path``)
    must not be analysed as its "[voice note]" placeholder — and the cursor must not
    advance past it, or the real transcript produced on a later run would never be
    analysed. So the delta is cut before the earliest such note *by ingestion
    id* (the cursor key); that note and anything ingested after it wait for a run
    where it has transcribed. Messages ingested before it are analysed normally and
    the cursor advances only up to them.

    A note whose audio never downloaded (``media_path is None``) is *not* held — it
    is unrecoverable, so it surfaces as a placeholder rather than wedging the chat
    forever. Caller gates this on ``transcription.enabled`` so a disabled feature
    never blocks analysis.
    """
    barrier = min(
        (
            m.id
            for m in messages
            if awaiting_transcript(m.transcription_status) and m.media_path
        ),
        default=None,
    )
    if barrier is None:
        return messages
    return [m for m in messages if m.id < barrier]


def _read_as_wav(path: Path) -> tuple[bytes, str]:
    """Return ``(wav_bytes, filename)`` for the hub, transcoding if needed.

    The hub raw-passes audio to whisper-server, which only decodes **WAV** — it
    400s on the OGG/Opus container WhatsApp voice notes arrive in (verified against
    the live hub). So any non-WAV input is transcoded to 16 kHz mono PCM WAV
    with ffmpeg first. Raises :class:`TranscriptionError` if ffmpeg is needed but
    not on PATH, with a clear remediation message.
    """
    if path.suffix.lower() == ".wav":
        return path.read_bytes(), path.name
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise TranscriptionError(
            f"{path.name} is not WAV and ffmpeg is not on PATH — the hub's whisper "
            "backend only accepts WAV. Install ffmpeg to transcribe voice notes."
        )
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", "pipe:1"],
            capture_output=True, check=True, creationflags=NO_WINDOW,
            timeout=_FFMPEG_WAV_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise TranscriptionError(
            f"ffmpeg timed out after {_FFMPEG_WAV_TIMEOUT_SECONDS}s transcoding {path.name}"
        ) from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        raise TranscriptionError(
            f"ffmpeg could not transcode {path.name}: "
            f"{detail.decode('utf-8', 'replace')[:200] or exc}"
        ) from exc
    return proc.stdout, path.stem + ".wav"


def transcribe_file(
    path: Path,
    *,
    base_url: str,
    model: str,
    language: str = "auto",
    timeout: float = 120.0,
    session: requests.Session | None = None,
) -> str:
    """Transcribe one audio file via the hub's OpenAI-shape Whisper endpoint.

    Transcribe-only (never ``task=translate``). ``language="auto"`` sends no
    language hint, so Whisper detects each note independently (right for mixed
    ES/EN); any other value is forwarded as the ISO hint. Non-WAV audio is
    transcoded to WAV first (see :func:`_read_as_wav`). Returns the flattened
    transcript; raises :class:`TranscriptionError` on transport/HTTP failure, and
    :class:`TranscriptionModelNotServed` when the hub does not list ``model``.
    """
    skip = hub_client.unserved(base_url, hub_client.TRANSCRIBE, model)
    if skip:
        raise TranscriptionModelNotServed(skip)
    url = f"{base_url.rstrip('/')}/v1/audio/transcriptions"
    data: dict[str, str] = {"model": model, "response_format": "json"}
    if language and language.lower() != "auto":
        data["language"] = language
    wav_bytes, filename = _read_as_wav(path)
    post = (session if session is not None else POOLED_SESSION).post
    try:
        response = post(
            url,
            data=data,
            files={"file": (filename, wav_bytes, "audio/wav")},
            headers=hub_client.client_id_headers(hub_client.TRANSCRIBE),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        # Can't reach the hub at all — every other pending note will fail identically.
        raise TranscriptionBackendDown(f"could not reach {url}: {exc}") from exc
    if response.status_code in (502, 503, 504):
        # Gateway-level failure (e.g. the hub's whisper proxy can't reach whisper-server) —
        # a whole-backend outage, not a defect in this particular file.
        raise TranscriptionBackendDown(
            f"hub returned {response.status_code}: {response.text[:500]}"
        )
    if response.status_code != 200:
        raise TranscriptionError(f"hub returned {response.status_code}: {response.text[:500]}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise TranscriptionError(f"hub returned non-JSON: {response.text[:200]}") from exc
    text = payload.get("text") if isinstance(payload, dict) else None
    if text is None:
        raise TranscriptionError(f"hub response had no 'text': {payload!r}")
    return _flatten(str(text))


def _build_transcriber(cfg: TranscriptionConfig) -> Transcriber:
    """A hub-backed :data:`Transcriber` bound to one reusable HTTP session."""
    session = requests.Session()

    def _transcribe(path: Path, language: str | None) -> str:
        return transcribe_file(
            path,
            base_url=cfg.audio_base_url,
            model=cfg.model,
            language=language or "auto",
            timeout=cfg.timeout_seconds,
            session=session,
        )

    return _transcribe


def detect_chat_language(conn: sqlite3.Connection, chat_id: int) -> str | None:
    """Infer a chat's language (ISO 639-1) from its stored text, or ``None``.

    Chats are single-language in practice, so the chat's own typed text is a strong
    prior for the language of a voice note in it — used as the Whisper ``language``
    hint so a note transcribes in its real language regardless of any backend
    auto-detect bias. Placeholder rows (``[voice note]``, ``[image]``, …) are
    excluded; below :data:`~src.hub.language_detect.MIN_DETECT_CHARS` of text we return
    ``None`` (too little to be sure) and let the backend auto-detect.
    """
    rows = conn.execute(
        "SELECT text FROM messages WHERE chat_id = ? AND text IS NOT NULL "
        "AND substr(text, 1, 1) != '[' ORDER BY id DESC LIMIT 40",
        (chat_id,),
    ).fetchall()
    return detect_language_code(" ".join(r["text"] for r in rows if r["text"]))


def _resolve_language(
    conn: sqlite3.Connection,
    cfg: TranscriptionConfig,
    chat_id: int,
    cache: dict[int, str | None],
) -> str | None:
    """The Whisper language hint for a note: an explicit config pin wins; otherwise
    the chat's detected language (cached per run). ``None`` → backend auto-detect."""
    if cfg.language and cfg.language.lower() != "auto":
        return cfg.language
    if chat_id not in cache:
        cache[chat_id] = detect_chat_language(conn, chat_id)
    return cache[chat_id]


def _delete_audio(buffer_dir: Path, media_path: str | None) -> None:
    """Best-effort delete of a transcribed/skipped voice note's audio file."""
    if not media_path:
        return
    try:
        path_inside(buffer_dir, media_path).unlink(missing_ok=True)
    except (OSError, PathRefused) as exc:
        logger.warning("⚠️ could not delete audio %s: %s", media_path, exc)


def _sweep_and_skip_stale(
    conn: sqlite3.Connection,
    cfg: TranscriptionConfig,
    buffer_dir: Path,
    outcome: TranscriptionOutcome,
    now: datetime | None,
) -> None:
    """Drop expired retained audio, then skip never-transcribed notes past the window."""
    window = cfg.window_days
    failed_window = cfg.failed_retry_days
    retain_days = cfg.audio_retention_days

    # 0) Retention sweep: drop audio for notes transcribed more than
    # `retain_days` ago. The transcript and 'done' status stay; only the file and
    # `media_path` go, so playback expires cleanly. Skipped when retention is off
    # (then no audio is ever retained in the first place).
    if retain_days > 0:
        for row in store.expired_retained_audio(conn, retain_days=retain_days, now=now):
            _delete_audio(buffer_dir, row["media_path"])
            store.clear_media_path(conn, int(row["id"]))
            outcome.swept += 1

    # 1) Backlog guard: never-attempted notes older than the window are skipped; a
    # note that already *failed* is given a longer leash (it's a transient outage, not
    # backlog) and only skipped once it's older than `failed_window`.
    for row in store.stale_voice_notes(
        conn, within_days=window, failed_within_days=failed_window, now=now
    ):
        _delete_audio(buffer_dir, row["media_path"])
        store.mark_transcription(conn, int(row["id"]), status=TRANSCRIPTION_SKIPPED_OLD)
        outcome.skipped_old += 1


def run_transcription_phase(
    conn: sqlite3.Connection,
    config: Config,
    *,
    transcriber: Transcriber | None = None,
    progress: Progress | None = None,
    now: datetime | None = None,
) -> TranscriptionOutcome:
    """Transcribe pending voice notes within the window; skip older ones.

    No-op (empty outcome) when transcription is disabled. Audio paths resolve
    relative to ``config.linked_device_dir`` (the sidecar's buffer dir). Each note
    is handled independently — a failure marks that row 'failed' (retried next run)
    and never raises out of the phase, so analysis of the rest always proceeds.
    """
    outcome = TranscriptionOutcome()
    cfg = config.transcription
    if not cfg.enabled:
        return outcome

    buffer_dir = config.linked_device_dir
    window = cfg.window_days
    failed_window = cfg.failed_retry_days
    retain_days = cfg.audio_retention_days

    _sweep_and_skip_stale(conn, cfg, buffer_dir, outcome, now)

    pending = store.pending_transcriptions(
        conn, within_days=window, failed_within_days=failed_window, now=now
    )
    if not pending:
        notes = []
        if outcome.skipped_old:
            notes.append(f"skipped {outcome.skipped_old} old voice note(s)")
        if outcome.swept:
            notes.append(f"swept {outcome.swept} expired audio file(s)")
        if notes:
            emit(progress, "• transcription: " + ", ".join(notes))
        return outcome

    transcribe = transcriber if transcriber is not None else _build_transcriber(cfg)
    lang_cache: dict[int, str | None] = {}
    for idx, row in enumerate(pending):
        msg_id = int(row["id"])
        audio = buffer_dir / row["media_path"]
        if not audio.exists():
            # Audio gone (cleared out of band) — unrecoverable, not a transient
            # failure: 'failed' would keep `media_path` set, so this phantom
            # file gets retried every scan up to `failed_retry_days` *and*
            # `hold_back_untranscribed` holds the whole chat's cursor on it for
            # that entire window. 'skipped_old' clears `media_path`
            # (store.mark_transcription), so the note surfaces as its
            # "[voice note]" placeholder immediately and the cursor moves on.
            logger.warning("⚠️ voice note %s: audio file missing (%s)", msg_id, audio)
            store.mark_transcription(conn, msg_id, status=TRANSCRIPTION_SKIPPED_OLD)
            outcome.skipped_old += 1
            continue
        language = _resolve_language(conn, cfg, int(row["chat_id"]), lang_cache)
        try:
            transcript = transcribe(audio, language)
        except TranscriptionBackendDown as exc:
            # The whole backend is down — every remaining note would fail identically.
            # Stop now, one clear line, and leave them exactly as they are (still
            # 'pending'/'failed') so the next scan retries them; don't churn N doomed
            # POSTs or log N copies of the same error.
            remaining = len(pending) - idx
            if isinstance(exc, TranscriptionModelNotServed):
                why = "model not served"  # already logged by the served-model check
            else:
                why = "whisper backend unreachable"
                logger.warning("⚠️ transcription backend unreachable, aborting batch: %s", exc)
            outcome.backend_down = True
            emit(
                progress,
                f"• transcription: {why} — skipping {remaining} "
                f"pending note(s), will retry next scan ({exc})",
            )
            break
        except Exception as exc:  # noqa: BLE001 — isolate: one failure can't block the rest
            logger.warning("⚠️ voice note %s transcription failed: %s", msg_id, exc)
            store.mark_transcription(conn, msg_id, status=TRANSCRIPTION_FAILED)
            outcome.failed += 1
            continue
        keep_media = retain_days > 0
        store.mark_transcription(
            conn, msg_id, status=TRANSCRIPTION_DONE, transcript=transcript, keep_media=keep_media
        )
        if not keep_media:
            _delete_audio(buffer_dir, row["media_path"])
        outcome.done += 1

    if not outcome.backend_down:
        emit(
            progress,
            f"• transcription: {outcome.done} done, {outcome.failed} failed"
            + (f", {outcome.skipped_old} skipped (old)" if outcome.skipped_old else "")
            + (f", {outcome.swept} audio swept" if outcome.swept else ""),
        )
    return outcome
