"""Application factory: `uvicorn schoolsync.main:app` (make run)."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import api, problems
from .builds import BuildWorker
from .config import Settings, load_settings, load_tenant_keys
from .db import make_pool


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or load_settings()
        problems.setup_logging(cfg.log_level)
        app.state.keys = load_tenant_keys(cfg.tenants_file)
        app.state.pool = make_pool(cfg)
        app.state.worker = BuildWorker(app.state.pool, cfg.build_workers)
        app.state.worker.start()
        try:
            yield
        finally:
            app.state.worker.stop()
            app.state.pool.close()

    app = FastAPI(title="SchoolSync schema registry and clean-table service", version="1.0.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    problems.install(app)
    app.include_router(api.router)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    return app


app = create_app()
