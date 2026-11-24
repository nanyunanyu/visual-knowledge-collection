from __future__ import annotations

import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import batches, discovery, provider, records, settings, sources, vision, workers
from . import db as storage
from . import settings as config_store
from .constants import APP_VERSION


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    worker = workers.start_daemon(discovery.run_worker, args=(stop,), name="gallery-worker")
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)


app = FastAPI(lifespan=lifespan, title="多学科视觉知识生产工作台", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health():
    return {"ok": True, "model_configured": config_store._public_profile("vision")["configured"],
            "agent_configured": config_store._public_profile("agent")["configured"]}

@app.get("/api/config")
def config():
    return {"agent": config_store._public_profile("agent"), "vision": config_store._public_profile("vision"),
            "codex_cli_available": __import__("shutil").which("codex") is not None,
            "collector": config_store._collector_options(), "discovery": discovery.config()}

@app.get("/api/dashboard")
def dashboard():
    with storage.connect() as db:
        total = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        batches = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        statuses = {r[0]: r[1] for r in db.execute("SELECT status,COUNT(*) FROM records GROUP BY status")}
        quality_review = db.execute("SELECT COUNT(*) FROM records WHERE quality='review'").fetchone()[0]
        missing_license = db.execute("SELECT COUNT(*) FROM provenance WHERE verified=0 OR license=''").fetchone()[0]
        disciplines = db.execute("SELECT COUNT(DISTINCT discipline) FROM records").fetchone()[0]
        recent = db.execute("SELECT id,name,status,created_at,source_name FROM batches ORDER BY created_at DESC LIMIT 8").fetchall()
        distribution = db.execute("SELECT discipline,COUNT(*) AS count FROM records GROUP BY discipline ORDER BY count DESC LIMIT 8").fetchall()
        model_calls, model_tokens = db.execute("SELECT COUNT(*),COALESCE(SUM(input_tokens+output_tokens),0) FROM model_usage").fetchone()
    return {"records": total, "batches": batches, "statuses": statuses,
            "quality_review": quality_review, "missing_license": missing_license,
            "model_calls": model_calls, "model_tokens": model_tokens,
            "disciplines": disciplines, "recent": [storage.row_dict(r) for r in recent],
            "distribution": [storage.row_dict(r) for r in distribution]}


app.include_router(settings.router)
app.include_router(provider.router)
app.include_router(sources.router)
app.include_router(records.router)
app.include_router(vision.router)
app.include_router(batches.router)
app.include_router(discovery.router)

storage.init_db()
