import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import (
    SessionLocal,
    check_db_connectivity,
    ensure_current_engine,
    get_db,
    session_scope,
)
from app.core.timezone import now_utc, to_local
from app.schemas.health import HealthCheckResponse, SimpleHealthResponse
from app.services.health_service import (
    _resolve_active_telegram_token,
    check_deploy_lifecycle_subsystem,
    check_storage_subsystem,
    check_telegram_subsystem,
    check_ui_subsystem,
    classify_db_failure_reason,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_ORIG_CHECK_DB_CONNECTIVITY = check_db_connectivity


def _run_db_probe(request: Optional[Request] = None) -> Tuple[bool, Optional[str], float]:
    """Execute DB connectivity + schema probe, respecting FastAPI get_db test overrides."""
    started = time.perf_counter()
    override_fn = request.app.dependency_overrides.get(get_db) if request is not None else None
    if override_fn is not None and check_db_connectivity is _ORIG_CHECK_DB_CONNECTIVITY:
        gen = override_fn()
        session = next(gen)
        try:
            db_connected, db_error = check_db_connectivity(session=session)
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
            except Exception:
                pass
    else:
        db_connected, db_error = check_db_connectivity()
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return db_connected, db_error, latency_ms


def _run_with_optional_db(request: Request, fn: Any) -> Tuple[int, Dict[str, Any]]:
    """Run `fn(db_or_none)` using either FastAPI's get_db override or a short-lived SessionLocal."""
    override_fn = request.app.dependency_overrides.get(get_db)
    if override_fn is not None:
        gen = override_fn()
        session = next(gen)
        try:
            return fn(session)
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
            except Exception:
                pass

    db: Optional[Session] = None
    try:
        ensure_current_engine()
        db = SessionLocal()
    except Exception:
        db = None
    try:
        return fn(db)
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


@router.get("/health", response_model=SimpleHealthResponse, summary="Basic liveness probe")
def liveness_check() -> SimpleHealthResponse:
    """Basic health check verifying the FastAPI server process is running."""
    return SimpleHealthResponse(
        status="ok",
        app_name=settings.APP_NAME,
    )


@router.get("/health/live", summary="Process liveness probe")
def process_liveness_check() -> Dict[str, Any]:
    """Lightweight probe confirming the FastAPI/Uvicorn worker is responsive."""
    return {
        "status": "ok",
        "app_name": settings.APP_NAME,
        "environment": settings.ENVIRONMENT,
        "timestamp_utc": now_utc().isoformat(),
    }


@router.get("/health/db", response_model=HealthCheckResponse, summary="Database connectivity and schema readiness probe")
def readiness_check(request: Request, response: Response) -> HealthCheckResponse:
    """Readiness probe checking database connectivity, schema readiness, and clock sync."""
    db_connected, db_error, latency_ms = _run_db_probe(request)
    utc_now = now_utc()
    local_now = to_local(utc_now)

    client_error_msg = None
    reason = None
    if not db_connected:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        logger.error("Database health check failed: %s", db_error)
        client_error_msg = "Database connection unavailable"
        reason = classify_db_failure_reason(db_error)

    return HealthCheckResponse(
        status="healthy" if db_connected else "unhealthy",
        ok=db_connected,
        reason=reason,
        latency_ms=latency_ms,
        app_name=settings.APP_NAME,
        environment=settings.ENVIRONMENT,
        database_connected=db_connected,
        timezone=settings.DEFAULT_TIMEZONE,
        server_time_utc=utc_now,
        server_time_local=local_now.isoformat(),
        database_error=client_error_msg,
    )


@router.get("/health/storage", summary="Uploads and disk writability probe")
def storage_health_check() -> JSONResponse:
    """Verify uploads directory writability and sufficient free disk space."""
    code, payload = check_storage_subsystem()
    return JSONResponse(status_code=code, content=payload)


def _resolve_telegram_config_brief(request: Request) -> Tuple[bool, Optional[str]]:
    """Resolve active Telegram token in a short-lived DB session closed before HTTP calls."""
    if request.app.dependency_overrides.get(get_db) is not None:
        with session_scope(request.app) as db:
            return _resolve_active_telegram_token(db)

    db: Optional[Session] = None
    try:
        ensure_current_engine()
        db = SessionLocal()
        return _resolve_active_telegram_token(db)
    except Exception:
        return _resolve_active_telegram_token(None)
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


@router.get("/health/telegram", summary="Telegram Bot API integration probe")
def telegram_health_check(request: Request) -> JSONResponse:
    """Check active Telegram Bot API connectivity via getMe when configured."""
    tg_config = _resolve_telegram_config_brief(request)
    code, payload = check_telegram_subsystem(None, resolved_config=tg_config)
    return JSONResponse(status_code=code, content=payload)


@router.get("/health/ui", summary="Templates and static assets pipeline probe")
def ui_health_check(request: Request) -> JSONResponse:
    """Verify Jinja2 template rendering and required static assets exist."""
    code, payload = check_ui_subsystem(request)
    return JSONResponse(status_code=code, content=payload)


@router.get("/health/ready", summary="Deployment readiness probe (lifecycle, DB/schema, storage, UI)")
def deployment_readiness_check(request: Request) -> JSONResponse:
    """
    Readiness probe for deployment cutover and container healthchecks.
    Checks lifecycle locks/markers, DB connectivity + Alembic schema compatibility,
    uploads/data storage writability, and UI template/static asset integrity.
    """
    total_start = time.perf_counter()

    lifecycle_code, lifecycle_result = check_deploy_lifecycle_subsystem()
    db_connected, db_error, db_latency = _run_db_probe(request)
    db_result: Dict[str, Any] = {
        "status": "ok" if db_connected else "error",
        "latency_ms": db_latency,
    }
    if not db_connected:
        logger.error("Deployment readiness DB check failed: %s", db_error)
        db_result["reason"] = classify_db_failure_reason(db_error)

    storage_code, storage_result = check_storage_subsystem()
    ui_code, ui_result = check_ui_subsystem(request)

    checks = {
        "lifecycle": lifecycle_result,
        "db": db_result,
        "storage": storage_result,
        "ui": ui_result,
    }

    failed_subsystems: List[str] = []
    if lifecycle_code != 200:
        failed_subsystems.append("lifecycle")
    if not db_connected:
        failed_subsystems.append("db")
    if storage_code != 200:
        failed_subsystems.append("storage")
    if ui_code != 200:
        failed_subsystems.append("ui")

    total_latency_ms = round((time.perf_counter() - total_start) * 1000, 2)
    is_ready = len(failed_subsystems) == 0
    return JSONResponse(
        status_code=200 if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ready" if is_ready else "not_ready",
            "ok": is_ready,
            "failed_subsystems": failed_subsystems,
            "checks": checks,
            "total_latency_ms": total_latency_ms,
        },
    )


@router.get("/health/deep", summary="Aggregated deep subsystem health probe")
def deep_health_check(request: Request) -> JSONResponse:
    """Run all subsystem checks together and fail closed (503) if any required check fails."""
    total_start = time.perf_counter()

    db_connected, db_error, db_latency = _run_db_probe(request)
    db_result: Dict[str, Any] = {
        "status": "ok" if db_connected else "error",
        "latency_ms": db_latency,
    }
    if not db_connected:
        logger.error("Deep health DB check failed: %s", db_error)
        db_result["reason"] = classify_db_failure_reason(db_error)

    storage_code, storage_result = check_storage_subsystem()
    ui_code, ui_result = check_ui_subsystem(request)
    tg_config = _resolve_telegram_config_brief(request)
    tg_code, tg_result = check_telegram_subsystem(None, resolved_config=tg_config)

    checks = {
        "db": db_result,
        "storage": storage_result,
        "ui": ui_result,
        "telegram": tg_result,
    }

    failed_subsystems: List[str] = []
    if not db_connected:
        failed_subsystems.append("db")
    if storage_code != 200:
        failed_subsystems.append("storage")
    if ui_code != 200:
        failed_subsystems.append("ui")
    if tg_code != 200:
        failed_subsystems.append("telegram")

    total_latency_ms = round((time.perf_counter() - total_start) * 1000, 2)
    is_healthy = len(failed_subsystems) == 0
    return JSONResponse(
        status_code=200 if is_healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ok" if is_healthy else "degraded",
            "failed_subsystems": failed_subsystems,
            "checks": checks,
            "total_latency_ms": total_latency_ms,
        },
    )
