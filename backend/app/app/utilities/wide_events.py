"""
Wide Events Middleware for FastAPI
Implements the wide events pattern from https://loggingsucks.com/

Key principles:
1. One comprehensive event per request with ALL context
2. High-cardinality, high-dimensionality data
3. Build the event throughout the request lifecycle
4. Emit once at the end
5. Tail sampling: always keep errors, slow requests, VIP users
"""

import asyncio
import logging
import random
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utilities.axiom import get_axiom_client

logger = logging.getLogger(__name__)

INVESTMENTS_PATH_PREFIX = "/api/v1/investments"
INVESTMENT_QUERY_ALLOWLIST = {
    "skip",
    "limit",
    "asset_class",
    "asset_type",
    "currency",
    "market",
    "is_active",
    "account_id",
    "holding_id",
    "transaction_type",
    "refresh",
    "only_my_holdings",
}


def _http_context(request: Request) -> dict[str, Any]:
    """Build request metadata, redacting investment search input and raw URLs."""
    is_investment = request.url.path.startswith(INVESTMENTS_PATH_PREFIX)
    if is_investment:
        query_params = {
            key: value
            for key, value in request.query_params.items()
            if key in INVESTMENT_QUERY_ALLOWLIST
        }
        if "q" in request.query_params:
            query_params["search_query_present"] = True
            query_params["search_query_length"] = len(request.query_params["q"])
        url = str(request.url.replace(query=""))
        raw_referer = request.headers.get("referer")
        if raw_referer:
            referer_parts = urlsplit(raw_referer)
            referer = urlunsplit(
                (
                    referer_parts.scheme,
                    referer_parts.netloc,
                    referer_parts.path,
                    "",
                    "",
                )
            )
        else:
            referer = None
    else:
        query_params = dict(request.query_params)
        url = str(request.url)
        referer = request.headers.get("referer")

    return {
        "method": request.method,
        "path": request.url.path,
        "url": url,
        "scheme": request.url.scheme,
        "query_params": query_params,
        "user_agent": request.headers.get("user-agent"),
        "referer": referer,
        "host": request.headers.get("host"),
        "content_type": request.headers.get("content-type"),
    }


class WideEventsMiddleware:
    """
    Pure ASGI middleware that creates one comprehensive "wide event" per request.

    Avoids Starlette's BaseHTTPMiddleware stream/taskgroup overhead and only
    builds full HTTP/header metadata when a request is actually sampled.
    """

    def __init__(
        self,
        app: ASGIApp,
        service_name: str,
        service_version: str,
        deployment_id: str | None = None,
        region: str | None = None,
        environment: str = "production",
        sample_rate: float = 0.05,  # Sample 5% of successful requests
        slow_request_threshold_ms: int = 2000,  # P99 threshold
    ):
        self.app = app
        self.service_name = service_name
        self.service_version = service_version
        self.deployment_id = deployment_id
        self.region = region
        self.environment = environment
        self.sample_rate = sample_rate
        self.slow_request_threshold_ms = slow_request_threshold_ms

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start_perf = time.perf_counter()
        request_id = str(uuid.uuid4())
        path = scope.get("path", "")
        method = scope.get("method", "")
        is_investment = path.startswith(INVESTMENTS_PATH_PREFIX)

        event: dict[str, Any] = {
            "request_id": request_id,
            "http": {
                "method": method,
                "path": path,
            },
        }

        state = scope.setdefault("state", {})
        state["wide_event"] = event
        state["request_id"] = request_id

        status_code = 500
        content_length: str | None = None
        request_id_bytes = request_id.encode("ascii")

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, content_length
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", ()))
                for k, v in headers:
                    if k == b"content-length":
                        content_length = v.decode("latin-1")
                        break
                headers.append((b"x-request-id", request_id_bytes))
                message = {**message, "headers": headers}
            await send(message)

        error: Exception | None = None
        try:
            await self.app(scope, receive, send_wrapper)
            event["outcome"] = "error" if status_code >= 400 else "success"
            event["http"]["status_code"] = status_code
            if content_length is not None:
                event["http"]["content_length"] = content_length
        except Exception as e:
            error = e
            status_code = 500
            event["outcome"] = "error"
            event["http"]["status_code"] = 500

            if is_investment:
                event["error"] = {
                    "type": type(e).__name__,
                    "module": type(e).__module__,
                    "stack_trace": "".join(
                        traceback.format_list(traceback.extract_tb(e.__traceback__))
                    ),
                }
            else:
                event["error"] = {
                    "type": type(e).__name__,
                    "message": str(e),
                    "module": type(e).__module__,
                    "stack_trace": traceback.format_exc(),
                }
        finally:
            duration_ms = (time.perf_counter() - start_perf) * 1000.0
            event["duration_ms"] = round(duration_ms, 2)

            if is_investment:
                from app.utilities.investment_telemetry import (
                    finalize_investment_response,
                )

                finalize_investment_response(Request(scope), status_code)

            if duration_ms < 100:
                event["performance"] = "fast"
            elif duration_ms < 500:
                event["performance"] = "normal"
            elif duration_ms < 2000:
                event["performance"] = "slow"
            else:
                event["performance"] = "very_slow"

            if self._should_sample(event, duration_ms):
                axiom_client = get_axiom_client()
                if axiom_client:
                    req = Request(scope)
                    event["_time"] = datetime.utcnow().isoformat() + "Z"
                    event["trace_id"] = req.headers.get("X-Trace-ID", request_id)
                    event["service"] = self.service_name
                    event["version"] = self.service_version
                    event["environment"] = self.environment
                    event["deployment_id"] = self.deployment_id
                    event["region"] = self.region
                    http_ctx = _http_context(req)
                    http_ctx["status_code"] = status_code
                    http_ctx["content_length"] = content_length
                    event["http"] = http_ctx
                    client = scope.get("client")
                    event["network"] = {
                        "client_ip": client[0] if client else None,
                        "client_port": client[1] if client else None,
                    }
                    try:
                        if hasattr(axiom_client, "enqueue"):
                            axiom_client.enqueue(event)
                        else:
                            await asyncio.wait_for(axiom_client.log(event), timeout=0.25)
                    except Exception:
                        logger.exception("Axiom event emission failed")

            if error is not None:
                raise error

    def _should_sample(self, event: dict[str, Any], duration_ms: float) -> bool:
        """
        Tail sampling logic: intelligently decide which events to keep

        Always keep:
        1. Errors (4xx, 5xx)
        2. Slow requests (above threshold)
        3. VIP/Enterprise users (if marked in event)
        4. Specific endpoints (if marked in event)

        Random sample the rest based on sample_rate
        """

        # Always keep errors
        if event.get("outcome") == "error":
            event["sampling_reason"] = "error"
            return True

        status_code = event.get("http", {}).get("status_code", 200)
        if status_code >= 400:
            event["sampling_reason"] = "http_error"
            return True

        # Always keep slow requests (above p99 threshold)
        if duration_ms > self.slow_request_threshold_ms:
            event["sampling_reason"] = "slow_request"
            return True

        # Always keep VIP/Enterprise users
        user_context = event.get("user", {})
        if (
            user_context.get("is_superuser")
            or user_context.get("subscription_tier") == "enterprise"
        ):
            event["sampling_reason"] = "vip_user"
            return True

        # Always keep if explicitly marked for debugging
        if event.get("force_log") or event.get("debug_mode"):
            event["sampling_reason"] = "debug_mode"
            return True

        # Always keep WhatsApp webhook requests (critical business flow)
        path = event.get("http", {}).get("path", "")
        if "/whatsapp/webhook" in path:
            event["sampling_reason"] = "critical_endpoint"
            return True

        # Random sample the rest
        if random.random() < self.sample_rate:
            event["sampling_reason"] = "random_sample"
            return True

        event["sampling_reason"] = "not_sampled"
        return False


def enrich_event(request: Request, **kwargs: Any) -> None:
    """
    Convenience function to add context to the wide event.

    Use this in your endpoints to add business context:

    Example:
        enrich_event(
            request,
            user={
                "id": user.id,
                "email": user.email,
                "subscription": user.subscription,
                "account_age_days": (datetime.now() - user.created_at).days,
            },
            business={
                "transaction_type": "expense",
                "amount_cents": 12500,
                "category": "food",
            }
        )

    A dict is merged one level deep into what earlier calls recorded under
    the same key, so `operation={"ai_skipped": ...}` followed by
    `operation={"type": ...}` keeps both; later values win. Any other value
    replaces the previous one.
    """
    if not hasattr(request.state, "wide_event"):
        return
    event = request.state.wide_event
    for key, value in kwargs.items():
        current = event.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            value = {**current, **value}
        event[key] = value


def mark_for_logging(request: Request) -> None:
    """Force this request to be logged regardless of sampling"""
    if hasattr(request.state, "wide_event"):
        request.state.wide_event["force_log"] = True


def get_request_id(request: Request) -> str | None:
    """Get the request ID for this request"""
    return getattr(request.state, "request_id", None)


class _Timer:
    __slots__ = ("ms",)

    def __init__(self) -> None:
        self.ms: float = 0.0


@contextmanager
def timed():
    """Context manager that measures elapsed time in milliseconds.

    Usage::

        with timed() as t:
            await some_async_call()
        print(t.ms)  # elapsed milliseconds
    """
    t = _Timer()
    start = time.perf_counter()
    try:
        yield t
    finally:
        t.ms = round((time.perf_counter() - start) * 1000.0, 2)
