"""
FastAPI application entrypoint for Study-AI Platform API.

Provides:
- Lifespan startup/shutdown hooks (warms/verifies MySQL pool safely without blocking boot).
- Structured request timing & correlation ID middleware (`X-Request-ID`, `X-Process-Time-Ms`).
- Environment-aware CORS configuration (`CORS_ALLOW_ORIGINS` in `.env`).
- Consistent global exception handlers (zero credential/traceback leaks to clients).
- Lightweight `/health` endpoint with optional `information_schema` diagnostics.
- Registration of academic & study routers (`courses`, `subjects`, `study_goals`,
  `exams`, `topics`, `study_techniques`, `study_sessions`, `study_tasks`).
"""

from contextlib import asynccontextmanager
import logging
import os
import time
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mysql.connector import errors as mysql_errors

from app.database import (
    check_database_health,
    describe_database_error,
    get_pool,
    load_database_config,
    reset_pool,
)
from app.routers import (
    ai,
    courses,
    exams,
    quizzes,
    study_goals,
    study_materials,
    study_sessions,
    study_tasks,
    study_techniques,
    subjects,
    topics,
)

# ==========================================
# LOGGING & CONFIGURATION
# ==========================================
APP_TITLE = "Study-AI Platform API"
APP_VERSION = "0.6.0"
APP_DESCRIPTION = (
    "Production-grade backend API for academic tracking, study goals, exams, "
    "topics, study sessions, tasks, materials, and future ML predictions."
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("study_ai.api")


def _parse_cors_origins() -> list[str]:
    """
    Reads `CORS_ALLOW_ORIGINS` as a comma-separated list.
    Defaults to '*' for local development (desktop/web clients).
    """
    raw = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"]
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


# ==========================================
# LIFESPAN (STARTUP / SHUTDOWN)
# ==========================================
@asynccontextmanager
async def lifespan(_: FastAPI):
    """
    Initializes logging and checks MySQL pool connectivity on startup.
    If MySQL is temporarily down during boot, logs a warning instead of
    crashing so the server can recover automatically on later requests.
    """
    logger.info("Starting %s v%s...", APP_TITLE, APP_VERSION)
    try:
        cfg = load_database_config()
        get_pool()
        logger.info(
            "MySQL pool '%s' ready (database='%s', pool_size=%d).",
            cfg.pool_name,
            cfg.database,
            cfg.pool_size,
        )
    except Exception as exc:
        logger.warning(
            "Database pool warm-up skipped or unavailable at startup: %s", exc
        )

    yield

    reset_pool()
    logger.info("%s shut down cleanly.", APP_TITLE)


# ==========================================
# APPLICATION & MIDDLEWARE
# ==========================================
app = FastAPI(
    title=APP_TITLE,
    description=APP_DESCRIPTION,
    version=APP_VERSION,
    lifespan=lifespan,
)

cors_origins = _parse_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=(cors_origins != ["*"]),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Location", "X-Request-ID", "X-Process-Time-Ms"],
)


@app.middleware("http")
async def add_observability_headers(request: Request, call_next):
    """Attaches request correlation ID and server processing time in milliseconds."""
    request_id = request.headers.get("X-Request-ID") or uuid4().hex[:12]
    start = time.perf_counter()

    response = await call_next(request)

    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Process-Time-Ms"] = str(elapsed_ms)

    # Skip noisy health/docs logs unless slow or failing
    if response.status_code >= 400 or request.url.path not in {"/health", "/favicon.ico"}:
        logger.info(
            "[%s] %s %s -> %d (%.2f ms)",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
    return response


# ==========================================
# GLOBAL EXCEPTION HANDLERS
# ==========================================
@app.exception_handler(mysql_errors.PoolError)
async def handle_pool_error(request: Request, exc: mysql_errors.PoolError):
    logger.warning("MySQL pool exhausted on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "Database connection pool is busy. Please retry shortly."},
        headers={"Retry-After": "1"},
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_: Request, exc: RequestValidationError):
    """Formats Pydantic/FastAPI validation errors cleanly."""
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Request validation failed.",
            "errors": exc.errors(),
        },
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception):
    """Catches unhandled exceptions so internal tracebacks never leak to clients."""
    logger.exception(
        "Unhandled server error on %s %s.", request.method, request.url.path
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected internal server error occurred."},
    )


# ==========================================
# ROUTERS
# ==========================================
app.include_router(courses.router)
app.include_router(subjects.router)
app.include_router(study_goals.router)
app.include_router(exams.router)
app.include_router(topics.router)
app.include_router(study_techniques.router)
app.include_router(study_sessions.router)
app.include_router(study_tasks.router)
app.include_router(study_materials.router)
app.include_router(quizzes.router)
app.include_router(ai.router)


# ==========================================
# SYSTEM & HEALTH ENDPOINTS
# ==========================================
@app.get("/", tags=["System"], summary="API Root")
def root() -> dict[str, Any]:
    return {
        "name": APP_TITLE,
        "version": APP_VERSION,
        "status": "running",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health", tags=["System"], summary="Database & API Health Check")
def health_check(
    include_stats: bool = Query(
        default=False,
        description="If `true`, also queries `information_schema` for table and view counts.",
    ),
) -> dict[str, Any]:
    try:
        db_info = check_database_health(include_schema_stats=include_stats)
        return {
            "status": "ok" if db_info.get("connected") else "degraded",
            "version": APP_VERSION,
            "database": db_info,
        }
    except mysql_errors.Error as err:
        logger.warning("Health check failed: %s", err)
        raise HTTPException(
            status_code=503,
            detail=describe_database_error(err),
            headers={"Retry-After": "1"},
        ) from err