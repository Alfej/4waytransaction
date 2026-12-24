from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Ensure backend/ is importable when pytest runs from repo root or backend/
BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ["GROQ_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["CONTRACT_PATH"] = str(REPO_ROOT / "contracts" / "recon_schemas.json")

from app.config import get_settings
from app.contract import clear_contract_cache
from app.db import Base


@pytest.fixture()
def db_session(tmp_path: Path):
    get_settings.cache_clear()
    clear_contract_cache()
    os.environ["UPLOAD_STORAGE_DIR"] = str(tmp_path / "uploads")
    db_file = tmp_path / "test_recon.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
