from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from app.config import get_settings
from app.constants import DETERMINISTIC_FALLBACK_TAG

logger = logging.getLogger(__name__)


def _extract_json_object(text: str) -> dict[str, Any]:
    """Robustly extract a JSON object from an LLM response."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if match:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("LLM response did not contain a valid JSON object")


def _is_non_retryable_model_error(exc: Exception) -> bool:
    """Detect missing/deprecated/unauthorized model errors so we fail over immediately."""
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "model_not_found",
            "does not exist",
            "decommissioned",
            "not supported",
            "error code: 404",
            "status_code=404",
        )
    )


class GroqJSONClient:
    """OpenAI-compatible Groq client with multi-model failover, retry/backoff, and deterministic fallback."""

    def __init__(self, *, client_factory=None) -> None:
        self.settings = get_settings()
        self._client_factory = client_factory

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.groq_api_key and self.settings.groq_api_key.strip())

    def model_chain(self) -> list[str]:
        """Ordered, deduplicated model failover chain: primary -> fallback models."""
        candidates = [self.settings.groq_model.strip()]
        for part in (self.settings.groq_fallback_models or "").split(","):
            name = part.strip()
            if name:
                candidates.append(name)
        chain: list[str] = []
        for m in candidates:
            if m and m not in chain:
                chain.append(m)
        return chain

    def call_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        temperature: float = 0.0,
    ) -> tuple[dict[str, Any] | None, str]:
        """Try primary Groq model, then fallback Groq models; return (parsed_json_or_none, source_tag)."""
        if not self.is_configured:
            logger.info("GROQ_API_KEY not set; using deterministic fallback")
            return None, DETERMINISTIC_FALLBACK_TAG

        if self._client_factory is not None:
            client = self._client_factory()
        else:
            try:
                from openai import OpenAI  # imported lazily so unit tests work cleanly without key
            except ImportError:
                logger.warning("openai SDK not installed; using deterministic fallback")
                return None, DETERMINISTIC_FALLBACK_TAG

            client = OpenAI(
                api_key=self.settings.groq_api_key.strip(),
                base_url=self.settings.groq_base_url.strip(),
                timeout=self.settings.groq_timeout_seconds,
            )

        max_retries = max(0, int(self.settings.groq_max_retries))
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, default=str)},
        ]
        models = self.model_chain()
        last_err: Exception | None = None

        for model_idx, model_name in enumerate(models):
            for attempt in range(max_retries + 1):
                try:
                    resp = client.chat.completions.create(
                        model=model_name,
                        messages=messages,
                        temperature=temperature,
                        response_format={"type": "json_object"},
                    )
                    content = resp.choices[0].message.content or ""
                    parsed = _extract_json_object(content)
                    if model_idx > 0:
                        logger.info(
                            "Groq failover succeeded on model '%s' (after %d earlier model failure(s))",
                            model_name,
                            model_idx,
                        )
                    return parsed, f"groq:{model_name}"
                except Exception as exc:
                    last_err = exc
                    if _is_non_retryable_model_error(exc):
                        logger.warning(
                            "Groq model '%s' unavailable (%s); failing over immediately to next model.",
                            model_name,
                            exc,
                        )
                        break
                    logger.warning(
                        "Groq model '%s' attempt %s/%s failed: %s",
                        model_name,
                        attempt + 1,
                        max_retries + 1,
                        exc,
                    )
                    if attempt < max_retries:
                        time.sleep(min(2.0 ** attempt, 4.0))

        logger.error(
            "All Groq models %s failed; falling back deterministically: %s",
            models,
            last_err,
        )
        return None, DETERMINISTIC_FALLBACK_TAG
