"""FastAPI application factory and core routers."""

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.audit_routes import router as audit_router
from app.auth.routes import router as auth_router
from app.config import get_settings
from app.db import check_db_connection
from app.exports.routes import router as exports_router
from app.notifications.routes import router as notifications_router
from app.products.routes import router as products_router
from app.ui.routes import router as ui_router
from app.workflow.routes import router as workflow_router


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.rule_engine_version,
        docs_url="/docs" if not settings.is_production else None,
        redoc_url=None,
    )

    @application.get("/healthz", tags=["system"])
    def healthz() -> JSONResponse:
        db_ok, db_error = check_db_connection()
        payload: dict[str, object] = {
            "status": "ok" if db_ok else "degraded",
            "db": "ok" if db_ok else "error",
            "rule_engine_version": settings.rule_engine_version,
            "env": settings.app_env,
        }
        if db_error:
            payload["db_error"] = db_error
        return JSONResponse(status_code=200 if db_ok else 503, content=payload)

    application.include_router(auth_router)
    application.include_router(products_router)
    application.include_router(exports_router)
    application.include_router(notifications_router)
    application.include_router(workflow_router)
    application.include_router(audit_router)
    application.include_router(ui_router)

    return application


app = create_app()
