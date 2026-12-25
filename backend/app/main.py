from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.api.routes import router as api_router
from app.config import get_settings
from app.constants import DETERMINISTIC_FALLBACK_TAG
from app.contract import load_contract
from app.db import SessionLocal, init_db
from app.services.rule_engine import ensure_default_active_rule


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with SessionLocal() as db:
        ensure_default_active_rule(db)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="Recon AI — 4-Way Bank Reconciliation Platform",
        version="1.0.0",
        description="Deterministic 4-way reconciliation core with PII-masked Groq schema, NL rule, and clustered RCA agents.",
        lifespan=lifespan,
    )
    app.include_router(api_router)

    ui_root = Path(get_settings().ui_dir)
    static_dir = ui_root / "static"
    templates_dir = ui_root / "templates"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    templates = Jinja2Templates(directory=str(templates_dir)) if templates_dir.is_dir() else None

    @app.get("/health")
    def health() -> dict[str, object]:
        from app.llm_client import GroqJSONClient

        return {
            "status": "ok",
            "groq_mode": "live" if bool(get_settings().groq_api_key.strip()) else DETERMINISTIC_FALLBACK_TAG,
            "groq_model_chain": GroqJSONClient().model_chain(),
            "contract_version": load_contract()["contract_version"],
        }

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        if not templates:
            return HTMLResponse("<h1>Recon AI API running</h1><p>Open /docs for OpenAPI UI.</p>")
        contract = load_contract()
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "contract": contract,
                "groq_live": bool(get_settings().groq_api_key.strip()),
                "groq_model": get_settings().groq_model,
            },
        )

    return app


app = create_app()
