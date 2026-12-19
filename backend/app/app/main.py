import logging
import math
import os
import random
import secrets
from contextlib import AsyncExitStack

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi_pagination import add_pagination as PaginationProvider
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.api_v1.api import api_router
from app.api.api_v2.api import api_router as api_router_v2
from app.api.api_v3.api import api_router as api_router_v3
from app.core.config import settings
from app.mcp_server.http import mcp_asgi_app, new_session_manager, well_known_router
from app.services.errors import ServiceError
from app.services.provider_errors import ProviderUnavailable
from app.utilities.axiom import get_axiom_client, initialize_axiom
from app.utilities.wide_events import WideEventsMiddleware, enrich_error, enrich_event

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DOCS_PATHS = {"/docs", "/redoc"}
TRUSTED_TYPES_DIRECTIVE = "require-trusted-types-for 'script'"

app = FastAPI(
    title=settings.PROJECT_NAME,
    version="0.9.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(ProviderUnavailable)
async def provider_unavailable_handler(
    request: Request, _exc: ProviderUnavailable
) -> JSONResponse:
    enrich_error(
        request,
        error_type="ProviderUnavailable",
        message="Market data is temporarily unavailable",
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Market data is temporarily unavailable"},
        headers={"Retry-After": "30"},
    )


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError) -> JSONResponse:
    # The same response raise_http's HTTPException gets from FastAPI.
    if exc.event_outcome:
        enrich_event(request, operation={"outcome": exc.event_outcome})
    detail = exc.detail()
    if exc.status_code >= 500:
        enrich_error(
            request,
            error_type=type(exc).__name__,
            code=exc.event_outcome,
            message=detail if isinstance(detail, str) else str(detail),
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=exc.headers() or None,
    )


@app.exception_handler(StarletteHTTPException)
async def tracked_http_exception_handler(
    request: Request, exc: StarletteHTTPException
):
    if exc.status_code >= 500:
        detail = exc.detail
        enrich_error(
            request,
            error_type=type(exc).__name__,
            message=detail if isinstance(detail, str) else str(detail),
        )
    return await http_exception_handler(request, exc)


def _json_safe(value):
    """Non-finite floats as strings: JSON has no Infinity or NaN."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def request_validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Like FastAPI's default, but a body with `Infinity` or `NaN` (which the
    # JSON parser accepts) can't make the 422 itself fail to serialize.
    errors = exc.errors()
    enrich_error(
        request,
        error_type="RequestValidationError",
        message=f"{len(errors)} validation error(s)",
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": _json_safe(jsonable_encoder(errors))},
    )


PaginationProvider(app)


# Initialize Axiom logging
@app.on_event("startup")
async def startup_event():
    """Initialize services on startup"""
    logger.info("🚀 Starting application...")

    # Initialize Axiom logging with wide events
    if settings.AXIOM_API_TOKEN:
        logger.info(
            f"📊 Initializing Axiom logging to dataset: {settings.AXIOM_DATASET}"
        )
        axiom_client = initialize_axiom(
            dataset=settings.AXIOM_DATASET,
            api_token=settings.AXIOM_API_TOKEN,
            batch_size=100,
            flush_interval=5.0,
            enabled=settings.AXIOM_ENABLED,
        )
        await axiom_client.start()
        logger.info("✅ Axiom logging initialized successfully")
    else:
        logger.warning(
            "⚠️  Axiom API token not configured - logging will be to stdout only"
        )

    # MCP session manager (stateless); the middleware also gates every request.
    if settings.MCP_ENABLED:
        app.state.mcp_stack = AsyncExitStack()
        await app.state.mcp_stack.enter_async_context(new_session_manager().run())


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    logger.info("👋 Shutting down application...")

    # Release scans cancelled just before shutdown, so they don't
    # show as running until their claim goes stale.
    from app.services.place_classifier import (
        wait_for_cleanup as wait_for_place_cleanup,
    )
    from app.services.recurring_detection import wait_for_cleanup

    await wait_for_cleanup()
    await wait_for_place_cleanup()

    stack = getattr(app.state, "mcp_stack", None)
    if stack is not None:
        await stack.aclose()

    # Flush any remaining logs to Axiom
    axiom_client = get_axiom_client()
    if axiom_client:
        logger.info("📤 Flushing remaining logs to Axiom...")
        await axiom_client.stop()
        logger.info("✅ Axiom client closed")


_BASE_CSP_DIRECTIVES = (
    "default-src 'self'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "script-src-elem 'self' 'unsafe-inline' https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js https://cdn.jsdelivr.net/npm/redoc@next/bundles/redoc.standalone.js",
    "style-src-elem 'self' 'unsafe-inline' https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css",
    "base-uri 'self'",
    "font-src 'self' https: data:",
    "frame-ancestors 'self'",
    "object-src 'none'",
    "script-src-attr 'none'",
)
_CSP_HEADER_DOCS = (
    b"content-security-policy",
    "; ".join(_BASE_CSP_DIRECTIVES).encode("ascii"),
)
_CSP_HEADER_DEFAULT = (
    b"content-security-policy",
    "; ".join((*_BASE_CSP_DIRECTIVES, TRUSTED_TYPES_DIRECTIVE)).encode("ascii"),
)


class CSPHeaderMiddleware:
    """Pure ASGI middleware that appends a precomputed CSP header with zero per-request string work."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header = (
            _CSP_HEADER_DOCS
            if scope.get("path") in DOCS_PATHS
            else _CSP_HEADER_DEFAULT
        )

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                headers.append(header)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(CSPHeaderMiddleware)


security = HTTPBasic()

# Note: Basic request logging is now handled by WideEventsMiddleware
# The old log_requests middleware has been replaced with comprehensive wide events


# CORS configuration.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://www.cleverbill.ing",
        "https://cleverbill.ing",
        "https://api.cleverbill.ing",
        "http://api.cleverbill.ing",
        "https://dev.cleverbill.ing",
        "http://dev.cleverbill.ing",
        "https://dev.cleverbill.ing/api/v1",
        "https://dashboard.cleverbill.ing",
        "http://dashboard.cleverbill.ing",
        "https://dashboard.cleverbill.ing/api/v1",
        "http://localhost:4321",
        "http://localhost",
        "http://localhost:4200",
        "http://localhost:3000",
        "http://localhost:8080",
        "https://localhost",
        "https://localhost:4200",
        "https://localhost:3000",
        "https://localhost:8080",
        "https://localhost:8888",
        "https://localhost:9000",
        *settings.BACKEND_CORS_ORIGINS,
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register WideEventsMiddleware LAST so it is OUTERMOST in Starlette's LIFO stack
# and wraps CORSMiddleware and CSPHeaderMiddleware.
app.add_middleware(
    WideEventsMiddleware,
    service_name=settings.PROJECT_NAME,
    service_version="0.9.0",
    deployment_id=settings.DEPLOYMENT_ID
    or os.getenv("RAILWAY_DEPLOYMENT_ID"),  # Auto-detect Railway
    region=settings.REGION or os.getenv("RAILWAY_REGION"),
    environment=settings.ENVIRONMENT,
    sample_rate=settings.AXIOM_SAMPLE_RATE,
    slow_request_threshold_ms=settings.AXIOM_SLOW_REQUEST_THRESHOLD_MS,
)


def get_current_username(credentials: HTTPBasicCredentials = Depends(security)):
    correct_username = secrets.compare_digest(credentials.username, settings.DOCS_USER)
    correct_password = secrets.compare_digest(
        credentials.password, settings.DOCS_PASSWORD
    )
    if not (correct_username and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


@app.get("/docs", include_in_schema=False)
async def get_swagger_documentation(_username: str = Depends(get_current_username)):
    return get_swagger_ui_html(openapi_url="/openapi.json", title="docs")


@app.get("/redoc", include_in_schema=False)
async def get_redoc_documentation(_username: str = Depends(get_current_username)):
    return get_redoc_html(openapi_url="/openapi.json", title="docs")


@app.get("/openapi.json", include_in_schema=False)
async def openapi(_username: str = Depends(get_current_username)):
    return get_openapi(title=app.title, version=app.version, routes=app.routes)


app.include_router(api_router, prefix=settings.API_V1_STR)
app.include_router(api_router_v2, prefix=settings.API_V2_STR)
app.include_router(api_router_v3, prefix=settings.API_V3_STR)
app.include_router(well_known_router)
# A Route (not app.mount) so POST /mcp is served without a 307 redirect to /mcp/.
app.router.add_route(
    "/mcp", mcp_asgi_app, methods=["GET", "POST", "DELETE"], include_in_schema=False
)


@app.get("/api/v1/utils/health-check/")
async def health_check():
    return {"status": "ok", "random_number": random.randint(1, 100)}
