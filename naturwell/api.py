from __future__ import annotations

from typing import Any
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .ai_providers import (
    get_ai_outreach_provider,
)
from .config import Settings
from .discovery import (
    QualificationEngine,
    get_discovery_adapter,
)
from .idempotency import IdempotencyEngine
from .logging import (
    generate_request_id,
    get_request_id,
    logger,
    set_request_id,
)
from .repository import Repository
from .outreach_orchestrator import OutreachOrchestrator
from .provider_gateway import ProviderException
from .services import (
    OutboundMailer,
)

settings = Settings.from_environment()
repo = Repository(settings.database_path)
mailer = OutboundMailer(repo, settings)
qualification_engine = QualificationEngine(repo)
discovery_adapter = get_discovery_adapter(
    adapter_type=settings.discovery_adapter_default,
    settings=settings,
)
ai_provider = get_ai_outreach_provider(settings, repo)
idempotency_engine = IdempotencyEngine(repo)
outreach_orchestrator = OutreachOrchestrator(repo, ai_provider)


def set_repository(new_repo: Repository) -> None:
    global repo, mailer, qualification_engine, discovery_adapter, idempotency_engine, ai_provider, outreach_orchestrator
    repo = new_repo
    mailer = OutboundMailer(repo, settings)
    qualification_engine = QualificationEngine(repo)
    discovery_adapter = get_discovery_adapter(
        adapter_type=settings.discovery_adapter_default,
        settings=settings,
    )
    idempotency_engine = IdempotencyEngine(repo)
    ai_provider = get_ai_outreach_provider(settings, repo)
    outreach_orchestrator = OutreachOrchestrator(repo, ai_provider)


def get_repository() -> Repository:
    return repo


# The interactive API docs map every endpoint; serve them only in TEST_MODE.
_DOCS_ENABLED = settings.test_mode

app = FastAPI(
    title="Naturwell Outreach Agent API",
    description="Human-approved outbound B2B outreach backend for Naturwell Healthcare.",
    version="2.0.0",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)


STATIC_DIR = Path(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def correlation_and_logging_middleware(request: Request, call_next: Any) -> Response:
    """
    Middleware attaching X-Request-ID header and correlating structured logs.
    Guarantees X-Request-ID is present on every request and response.
    """
    incoming_req_id = request.headers.get("X-Request-ID")
    req_id = incoming_req_id.strip() if incoming_req_id and incoming_req_id.strip() else generate_request_id()
    set_request_id(req_id)

    logger.debug(
        event="http_request_started",
        component="api",
        action="receive_request",
        entity_type="http_request",
        entity_id=request.url.path,
        request_id=req_id,
        details={
            "method": request.method,
            "path": request.url.path,
            "client": request.client.host if request.client else "unknown",
        },
    )

    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        path = request.url.path
        if path in ("/", "/control-center") or path.startswith("/static/"):
            # Make browsers revalidate the control center on every load so an
            # update never runs new HTML against a stale cached app.js/styles.css.
            response.headers["Cache-Control"] = "no-cache"
        return response
    except Exception as exc:
        logger.error(
            event="unhandled_exception",
            component="api",
            action="request_failed",
            entity_type="http_request",
            entity_id=request.url.path,
            request_id=req_id,
            details={"error_type": type(exc).__name__, "path": request.url.path},
        )
        raise exc


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    req_id = get_request_id()
    detail_str = str(exc.detail) if exc.detail is not None else "HTTP_ERROR"
    headers = dict(exc.headers or {})
    headers["X-Request-ID"] = req_id

    error_payload = {
        "error": {
            "code": detail_str,
            "message": detail_str,
            "request_id": req_id,
        },
        "detail": detail_str,
    }
    return JSONResponse(status_code=exc.status_code, content=error_payload, headers=headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    req_id = get_request_id()
    errors = exc.errors()
    msg = "; ".join([f"{'.'.join(str(l) for l in e.get('loc', []))}: {e.get('msg')}" for e in errors])
    headers = {"X-Request-ID": req_id}

    error_payload = {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": msg,
            "request_id": req_id,
        },
        "detail": errors,
    }
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content=error_payload, headers=headers)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    req_id = get_request_id()
    logger.error(
        event="unhandled_exception",
        component="api",
        action="internal_server_error",
        entity_type="http_request",
        entity_id=request.url.path,
        request_id=req_id,
        details={"error_type": type(exc).__name__, "path": request.url.path},
    )
    headers = {"X-Request-ID": req_id}
    error_payload = {
        "error": {
            "code": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected internal server error occurred.",
            "request_id": req_id,
        },
        "detail": "INTERNAL_SERVER_ERROR",
    }
    return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content=error_payload, headers=headers)


@app.exception_handler(ProviderException)
async def provider_exception_handler(request: Request, exc: ProviderException) -> JSONResponse:
    req_id = get_request_id()
    safe_msg = exc.sanitized_message
    logger.warning(
        event="provider_error",
        component="api",
        action="provider_error_response",
        entity_type="provider_error",
        entity_id=exc.code,
        request_id=req_id,
        details={"status_code": exc.status_code, "retryable": exc.retryable, "message": safe_msg},
    )
    headers = {"X-Request-ID": req_id}
    error_payload = {
        "error": {
            "code": exc.code,
            "message": safe_msg,
            "request_id": req_id,
        },
        "detail": safe_msg,
    }
    return JSONResponse(status_code=exc.status_code, content=error_payload, headers=headers)


# Route modules read the state above through this module, so import them last.
from .routes import health, ops, pilots, orchestration, leads, discovery, compliance, outreach, execution  # noqa: E402

for _module in (health, ops, pilots, orchestration, leads, discovery, compliance, outreach, execution):
    app.include_router(_module.router)
