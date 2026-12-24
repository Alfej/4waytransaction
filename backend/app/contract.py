from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import get_settings


@lru_cache(maxsize=1)
def load_contract() -> dict[str, Any]:
    path = Path(get_settings().contract_path)
    if not path.is_file():
        # Fallback relative to repo root
        alt = Path(__file__).resolve().parents[2] / "contracts" / "recon_schemas.json"
        if alt.is_file():
            path = alt
        else:
            raise FileNotFoundError(f"Static schema contract not found at {path}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def clear_contract_cache() -> None:
    load_contract.cache_clear()
