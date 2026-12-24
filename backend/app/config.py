from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


_REPO_ROOT = _default_repo_root()
_ENV_FILES = (_REPO_ROOT / ".env", Path(".env"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite:///./data/recon_ai.db"
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_models: str = "qwen/qwen3.8-27b,openai/gpt-oss-20b"
    groq_prompt_guard_enabled: bool = True
    groq_prompt_guard_model: str = "meta-llama/llama-prompt-guard-2-86m"
    groq_prompt_guard_fallback_model: str = "meta-llama/llama-prompt-guard-2-22m"
    groq_prompt_guard_threshold: float = 0.7
    groq_timeout_seconds: float = 30.0
    groq_max_retries: int = 2

    contract_path: str = str(_REPO_ROOT / "contracts" / "recon_schemas.json")
    upload_storage_dir: str = str(_REPO_ROOT / "data" / "uploads")
    ui_dir: str = str(_REPO_ROOT / "ui")
    max_upload_mb: int = 50
    enforce_maker_checker: bool = True
    log_level: str = "INFO"

    @field_validator(
        "database_url",
        "groq_api_key",
        "groq_base_url",
        "groq_model",
        "groq_fallback_models",
        "groq_prompt_guard_model",
        "groq_prompt_guard_fallback_model",
        "contract_path",
        "upload_storage_dir",
        "ui_dir",
        "log_level",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    def model_post_init(self, _context) -> None:
        # Resolve relative paths against repo root when running from backend/
        cp = Path(self.contract_path)
        if not cp.is_absolute() and not cp.exists():
            alt = _REPO_ROOT / cp
            if alt.exists():
                self.contract_path = str(alt.resolve())

        ud = Path(self.upload_storage_dir)
        if not ud.is_absolute():
            self.upload_storage_dir = str((_REPO_ROOT / ud).resolve())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
