from __future__ import annotations

import os
from types import SimpleNamespace

from app.config import get_settings
from app.llm_client import GroqJSONClient


def _make_fake_client(handler):
    class _Completions:
        def create(self, **kwargs):
            content = handler(kwargs["model"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    return _Client


def test_immediate_failover_on_404_and_retry_on_transient(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", "model-primary")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "model-fb-1,model-fb-2")
    monkeypatch.setenv("GROQ_MAX_RETRIES", "1")
    get_settings.cache_clear()

    try:
        calls: list[str] = []

        def handler(model: str) -> str:
            calls.append(model)
            if model == "model-primary":
                raise RuntimeError("Error code: 404 - The model `model-primary` does not exist")
            if model == "model-fb-1":
                raise RuntimeError("Rate limit 429")
            return '{"ok": true, "served_by": "fb2"}'

        client = GroqJSONClient(client_factory=_make_fake_client(handler))
        parsed, source = client.call_json("Return JSON", {"x": 1})

        # Primary 404 skipped retries immediately; fb-1 retried once; fb-2 succeeded!
        assert calls == ["model-primary", "model-fb-1", "model-fb-1", "model-fb-2"]
        assert parsed == {"ok": True, "served_by": "fb2"}
        assert source == "groq:model-fb-2"
    finally:
        monkeypatch.setenv("GROQ_API_KEY", "")
        get_settings.cache_clear()


def test_all_models_fail_returns_deterministic_fallback(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", "m1")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "m2")
    monkeypatch.setenv("GROQ_MAX_RETRIES", "0")
    get_settings.cache_clear()

    try:
        def handler(_model: str) -> str:
            raise RuntimeError("503 unavailable")

        client = GroqJSONClient(client_factory=_make_fake_client(handler))
        parsed, source = client.call_json("Return JSON", {"x": 1})

        assert parsed is None
        assert source == "deterministic_fallback"
    finally:
        monkeypatch.setenv("GROQ_API_KEY", "")
        get_settings.cache_clear()
