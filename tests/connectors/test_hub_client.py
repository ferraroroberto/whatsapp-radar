"""Every hub request names its feature, and an unserved model is not sent (offline)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.analysis import gmail_survey, summarize, transcription
from src.analysis.classify.classifier import ClassifierUnavailable, HubClassifier
from src.config import HubConfig
from src.hub import _loopback_http, hub_client

# Taken at import, before the suite-wide fixture replaces it for each test.
_REAL_SERVED_MODELS = hub_client.served_models
_BASE = "http://hub.test:8000"
_HUB = HubConfig(base_url=_BASE, model="model-a")


def _serve(monkeypatch: pytest.MonkeyPatch, *models: str) -> None:
    monkeypatch.setattr(hub_client, "served_models", lambda _base, _feature: frozenset(models))


class _FakeSdk:
    """Stands in for ``anthropic.Anthropic``: records how it was built and what it sent."""

    def __init__(self) -> None:
        self.built: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    def __call__(self, **kwargs: Any) -> _FakeSdk:
        self.built.append(kwargs)
        return self

    def _create(self, **kwargs: Any) -> Any:
        self.sent.append(kwargs)
        block = SimpleNamespace(type="text", text='{"action_required": false}')
        return SimpleNamespace(content=[block], stop_reason="end_turn")


def test_model_list_request_names_the_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_request(method: str, url: str, **kwargs: Any) -> Any:
        seen.update(method=method, url=url, headers=kwargs["headers"])
        return {"data": [{"id": "model-a"}, {"id": "alias-a"}]}

    monkeypatch.setattr(_loopback_http, "request", fake_request)

    served = _REAL_SERVED_MODELS(f"{_BASE}/", hub_client.CLASSIFY)

    assert served == {"model-a", "alias-a"}
    assert seen == {
        "method": "GET",
        "url": f"{_BASE}/v1/models",
        # term-app-exempt: pins the exact header the hub logs, this repository's own name
        "headers": {"X-Client-Id": "whatsapp-radar/classify"},
    }


@pytest.mark.parametrize("body", [{}, {"data": []}, {"data": "nope"}, []])
def test_unusable_model_list_is_not_confirmed(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    monkeypatch.setattr(_loopback_http, "request", lambda *_a, **_k: body)
    assert _REAL_SERVED_MODELS(_BASE, hub_client.CLASSIFY) is None


def test_unreachable_hub_skips_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_a: Any, **_k: Any) -> Any:
        raise _loopback_http.LoopbackError("unreachable", status=503)

    monkeypatch.setattr(_loopback_http, "request", down)
    monkeypatch.setattr(hub_client, "served_models", _REAL_SERVED_MODELS)

    assert hub_client.unserved(_BASE, hub_client.CLASSIFY, "model-a") is None


def test_unserved_model_is_logged_once_with_the_feature(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _serve(monkeypatch, "other")

    with caplog.at_level(logging.WARNING):
        reason = hub_client.unserved(_BASE, hub_client.SUMMARIZE, "model-a")

    assert reason is not None and "model-a" in reason
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1 and f"{hub_client.APP_ID}/summarize" in lines[0]


def test_classify_names_the_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = _FakeSdk()
    monkeypatch.setattr("anthropic.Anthropic", sdk)

    HubClassifier(_HUB).classify_traced("Class 4A Group", [], None)

    assert sdk.built[0]["default_headers"] == hub_client.client_id_headers(hub_client.CLASSIFY)


def test_classify_skips_an_unserved_model(monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = _FakeSdk()
    monkeypatch.setattr("anthropic.Anthropic", sdk)
    _serve(monkeypatch, "other")

    with pytest.raises(ClassifierUnavailable, match="does not serve"):
        HubClassifier(_HUB).classify_traced("Class 4A Group", [], None)

    assert sdk.sent == []


def test_gmail_survey_names_the_feature_and_skips_unserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk = _FakeSdk()
    monkeypatch.setattr("anthropic.Anthropic", sdk)
    config: Any = SimpleNamespace(hub=_HUB)

    gmail_survey._call_hub(config, [])
    assert sdk.built[0]["default_headers"] == hub_client.client_id_headers(hub_client.GMAIL_SURVEY)

    _serve(monkeypatch, "other")
    with pytest.raises(RuntimeError, match="does not serve"):
        gmail_survey._call_hub(config, [])
    assert len(sdk.sent) == 1


def test_summarize_names_the_feature_and_skips_unserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, str]] = []

    def fake_request(*_a: Any, **kwargs: Any) -> Any:
        sent.append(kwargs["headers"])
        return {"choices": [{"message": {"content": "gist"}}]}

    monkeypatch.setattr(_loopback_http, "request", fake_request)

    summarize.summarize(_BASE, "long text", model="model-a")
    assert sent == [hub_client.client_id_headers(hub_client.SUMMARIZE)]

    _serve(monkeypatch, "other")
    with pytest.raises(summarize.SummarizeError, match="does not serve") as caught:
        summarize.summarize(_BASE, "long text", model="model-a")
    assert caught.value.status == 503
    assert len(sent) == 1


class _FakeSession:
    def __init__(self) -> None:
        self.headers: list[Any] = []

    def post(self, _url: str, **kwargs: Any) -> Any:
        self.headers.append(kwargs.get("headers"))
        return SimpleNamespace(status_code=200, json=lambda: {"text": "hello"}, text="")


def test_transcribe_names_the_feature_and_skips_unserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wav = tmp_path / "note.wav"
    wav.write_bytes(b"RIFF")
    session: Any = _FakeSession()

    transcription.transcribe_file(wav, base_url=_BASE, model="model-a", session=session)
    assert session.headers == [hub_client.client_id_headers(hub_client.TRANSCRIBE)]

    _serve(monkeypatch, "other")
    with pytest.raises(transcription.TranscriptionModelNotServed):
        transcription.transcribe_file(wav, base_url=_BASE, model="model-a", session=session)
    assert len(session.headers) == 1
