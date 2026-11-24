from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .routes import ROUTES
from .v1 import router as v1
from ..constants import APP_VERSION
from ..errors import BusinessError
from ..infrastructure.database import engine
from ..jobs.repository import JobConflict


def create_app():
    app = FastAPI(title="多学科视觉知识生产工作台", version=APP_VERSION)
    app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
                       allow_methods=["*"], allow_headers=["*"])

    @app.exception_handler(BusinessError)
    async def business_error(_request, error):
        return JSONResponse(status_code=error.status_code, content={"detail": error.detail})

    @app.exception_handler(JobConflict)
    async def conflict(_request, error):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.get("/ready", include_in_schema=False)
    def readiness():
        try:
            with engine().connect() as connection:
                connection.execute(text("SELECT 1 FROM jobs LIMIT 1"))
        except (RuntimeError, SQLAlchemyError):
            return JSONResponse(status_code=503, content={"ok": False})
        return {"ok": True}

    # Register static paths before dynamic resource paths.
    routes = sorted(ROUTES, key=lambda route: (route[0].count("{"), -route[0].count("/")))
    overrides = {(route.path, method) for route in v1.routes for method in route.methods}
    app.include_router(v1)
    for path, method, action, options in routes:
        app.add_api_route("/api" + path, action, methods=[method], include_in_schema=False, **options)
        version_path = "/api/v1" + path.replace("/config", "/settings", 1) if path.startswith("/config") else "/api/v1" + path
        overridden = (version_path, method) in overrides or (
            method == "POST" and path in {"/batches/discovery", "/batches/from-sources", "/batches/{batch_id}/vision/retry", "/batches/{batch_id}/vision/recheck"}
        )
        if not overridden:
            app.add_api_route(version_path, action, methods=[method], **options)
    return app


app = create_app()
