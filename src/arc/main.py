"""Main FastAPI application setup for Arc."""

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from arc.api.auth_routes import auth_router
from arc.api.csrf import CSRFMiddleware
from arc.api.dev_auth import dev_auth_router
from arc.api.dev_controllers import dev_router
from arc.api.middleware import RequestTelemetryMiddleware
from arc.api.middleware_rate_limit import RateLimitMiddleware
from arc.api.routes import api_router

# Import app instance to register services
from arc.app import app as arc_app
from arc.db.connection import DuplicateKeyError
from arc.observability_logging import configure_observability_logging
from arc.security.google import GoogleConfig, GoogleOIDCService
from arc.security.session import SessionService
from arc.security.settings import get_security_settings
from arc.services.approval_sweep import ApprovalSweepRunner
from arc.services.llm import AiQuotaError
from arc.services.webhook_retry_sweep import WebhookRetrySweepRunner

logger = logging.getLogger(__name__)

# Structured application logging: stdlib only, correlation-ID
# filter, safe metadata content policy. Installed once at import time.
configure_observability_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the application and its background sweeps, and stop them on shutdown."""
    await arc_app.initialize()

    # Initialize Google OIDC service (if configured)
    settings = get_security_settings()
    if settings.google_oidc.is_configured:
        google_config = GoogleConfig(
            client_id=settings.google_oidc.client_id,
            client_secret=settings.google_oidc.client_secret,
            redirect_uri=settings.google_oidc.redirect_uri,
        )
        app.state.google_oidc_service = GoogleOIDCService(google_config, arc_app.db)
        logger.info("Google OIDC authentication enabled")
    else:
        app.state.google_oidc_service = None
        logger.info("Google OIDC not configured — using JWT authentication only")

    # Initialize session service
    app.state.session_service = SessionService(
        arc_app.db,
        expiry_hours=settings.session_expiry_hours,
    )
    app.state.db = arc_app.db

    # Start the background approval expiry sweep
    approval_service = arc_app.services.get("human_approval_service")
    if approval_service is not None:
        sweep_runner = ApprovalSweepRunner(approval_service)
        await sweep_runner.start()
        arc_app._sweep_runner = sweep_runner

    # Start the background webhook retry sweep (Issue #136, V2-ADR-019)
    webhook_pipeline_service = arc_app.services.get("webhook_pipeline_service")
    if webhook_pipeline_service is not None:
        retry_sweep_runner = WebhookRetrySweepRunner(webhook_pipeline_service)
        await retry_sweep_runner.start()
        arc_app._retry_sweep_runner = retry_sweep_runner

    yield

    # Stop the approval sweep before closing the database
    sweep_runner = getattr(arc_app, "_sweep_runner", None)
    if sweep_runner is not None:
        await sweep_runner.stop()

    # Stop the webhook retry sweep before closing the database
    retry_sweep_runner = getattr(arc_app, "_retry_sweep_runner", None)
    if retry_sweep_runner is not None:
        await retry_sweep_runner.stop()
    await arc_app.shutdown()


app = FastAPI(
    lifespan=lifespan,
    title="Arc",
    description="An AI-accessible brain for a company: cited answers and governed skills.",
    version="0.1.0",
)


@app.exception_handler(DuplicateKeyError)
async def duplicate_key_error_handler(request: Request, exc: DuplicateKeyError):
    """Handle duplicate key errors as 409 Conflict responses."""
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc)},
    )


@app.exception_handler(AiQuotaError)
async def ai_quota_handler(request: Request, exc: AiQuotaError):
    """The AI allowance is used up: say so, and when to come back."""
    headers = {}
    if exc.resets_at is not None:
        wait = (exc.resets_at - datetime.now(timezone.utc)).total_seconds()
        headers["Retry-After"] = str(max(1, int(wait)))
    return JSONResponse(status_code=429, content={"detail": str(exc)}, headers=headers)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Catch-all handler for unhandled exceptions.

    Preserves intentional HTTPException responses (4xx/5xx) by re-raising
    them for FastAPI's built-in handler. For all other exceptions, logs the
    full traceback server-side and returns a generic 500 to the client.
    Never exposes class names, messages, traceback, SQL details, filesystem
    paths, credentials, or other internal details.
    """
    if isinstance(exc, HTTPException):
        raise exc

    logger.error(
        "Unhandled exception on %s %s",
        request.method,
        request.url.path,
        exc_info=True,
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


# Observability-owned request correlation + best-effort HTTP telemetry.
# The service is resolved lazily per request so telemetry remains
# optional: until application startup completes, requests are still
# correlated via X-Request-ID but not persisted.
app.add_middleware(
    RequestTelemetryMiddleware,
    service_provider=lambda: arc_app.services.get("observability_service"),
)

# CSRF protection for state-changing requests (Double-Submit Cookie Pattern).
# Bearer token clients are exempt from CSRF validation.
app.add_middleware(CSRFMiddleware)

# Per-IP rate limiting on auth and webhook ingestion endpoints.
# Disabled via RATE_LIMIT_ENABLED=0; limits tunable via env vars.
app.add_middleware(RateLimitMiddleware)

# Include API router
app.include_router(api_router)

# Include auth routes (Google OIDC + session management)
app.include_router(auth_router)

# Development-only endpoints (membership provisioning and tenant-context
# scaffolding) are mounted ONLY when APP_ENV is explicitly set to
# "development". Fail closed: an unset APP_ENV must never expose them.
# They are NOT protected application endpoints; X-11 will replace them
# with endpoints backed by an authenticated principal.
if os.getenv("APP_ENV") == "development":
    app.include_router(dev_router)
    app.include_router(dev_auth_router)
