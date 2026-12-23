"""What every request to the local LLM hub shares: who sends it, and is the model served.

Each hub call names its feature in ``X-Client-Id: <repo>/<feature>``, so the
hub's request and error rows say who sent them. A caller asks :func:`unserved` before
sending a model, because a hub serves only the models it lists on ``GET /v1/models``.
"""

from __future__ import annotations

import logging

from src.hub import _loopback_http

logger = logging.getLogger(__name__)

# One id per feature that talks to the hub.
CLASSIFY = "classify"
GMAIL_SURVEY = "gmail-survey"
SUMMARIZE = "summarize"
TRANSCRIBE = "transcribe"
SPEAK = "speak"

# term-app-exempt: this public repository's own name, which the header must carry
APP_ID = "whatsapp-radar"
_MODELS_TIMEOUT = 5.0


def client_id_headers(feature: str) -> dict[str, str]:
    """The headers naming ``feature`` as the sender of one hub request."""
    return {"X-Client-Id": f"{APP_ID}/{feature}"}


def served_models(base_url: str, feature: str) -> frozenset[str] | None:
    """The model ids (aliases included) the hub lists; ``None`` is *not confirmed*."""
    try:
        body = _loopback_http.request(
            "GET",
            f"{base_url.rstrip('/')}/v1/models",
            error=_loopback_http.LoopbackError,
            service="local-llm-hub",
            timeout=_MODELS_TIMEOUT,
            headers=client_id_headers(feature),
        )
    except _loopback_http.LoopbackError as exc:
        logger.debug("hub model list not read for %s/%s: %s", APP_ID, feature, exc)
        return None
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return None
    return frozenset(str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")) or None


def unserved(base_url: str, feature: str, model: str) -> str | None:
    """Why ``feature`` must skip its call, logged once here, or ``None`` to send it.

    Only a model list that lacks ``model`` skips. A hub that gives no list leaves the
    question open, so the call goes out and reports its own failure.
    """
    served = served_models(base_url, feature)
    if served is None or model in served:
        return None
    reason = f"the local LLM hub does not serve model {model!r}"
    logger.warning("⚠️ %s/%s: %s; call skipped", APP_ID, feature, reason)
    return reason
