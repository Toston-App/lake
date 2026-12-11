"""Tests for Axiom client hardening, wide-event fixes, SQL metrics, and worker telemetry."""

from __future__ import annotations

import gzip
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Request, Response

from app.core.config import Settings
from app.db.session import _summarize_sql
from app.utilities import wide_events, worker_telemetry
from app.utilities.axiom import AxiomClient
from app.utilities.wide_events import (
    WideEventsMiddleware,
    _http_context,
    enrich_error,
    get_current_trace_id,
    record_db_query,
)
from app.utilities.worker_telemetry import track_worker_job


class _FakeAxiomClient:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def enqueue(self, event: dict, dataset: str | None = None) -> None:
        self.events.append(event)


def _make_request(
    path: str = "/api/v1/expenses/42",
    *,
    query: str = "",
    headers: list[tuple[bytes, bytes]] | None = None,
    route_path: str | None = "/api/v1/expenses/{expense_id}",
) -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": headers or [],
        "client": ("127.0.0.1", 5555),
        "server": ("api.test", 443),
    }
    if route_path is not None:
        scope["route"] = SimpleNamespace(path=route_path, name="get_expense")
    return Request(scope)


async def _run_mw(request: Request, handler, *, sample_rate: float = 1.0) -> Response:
    async def inner_app(scope, receive, send):
        resp = await handler(Request(scope, receive))
        await resp(scope, receive, send)

    mw = WideEventsMiddleware(
        inner_app,
        service_name="test-api",
        service_version="1.0.0",
        sample_rate=sample_rate,
    )
    status_code = 500
    resp_headers = {}
    body = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", ()):
                resp_headers[k.decode("latin-1")] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            body.append(message.get("body", b""))

    await mw(request.scope, receive, send)
    return Response(content=b"".join(body), status_code=status_code, headers=resp_headers)


@pytest.mark.asyncio
async def test_axiom_client_sends_gzip_and_retries_and_routes_datasets(caplog):
    requests_seen: list[tuple[str, dict, bytes]] = []
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        requests_seen.append((str(request.url), dict(request.headers), request.content))
        if attempt == 1:
            return httpx.Response(503, text="service unavailable")
        if "whatsapp-events" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "ingested": 0,
                    "failed": 1,
                    "failures": [{"error": "field limit exceeded"}],
                },
            )
        return httpx.Response(200, json={"ingested": 1, "failed": 0})

    client = AxiomClient(dataset="cleverbill", api_token="xaat-test", enabled=True)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    client.enqueue({"event": "http"})
    client.enqueue({"event": "wa"}, dataset="whatsapp-events")

    with caplog.at_level(logging.WARNING):
        await client.flush()

    await client._client.aclose()

    # 2 calls for default dataset (503 retry + 200) + 1 call for whatsapp-events
    assert len(requests_seen) == 3
    assert requests_seen[0][0].endswith("/datasets/cleverbill/ingest")
    assert requests_seen[1][0].endswith("/datasets/cleverbill/ingest")
    assert requests_seen[2][0].endswith("/datasets/whatsapp-events/ingest")

    # Payload is gzip-compressed valid JSON
    assert requests_seen[1][1]["content-encoding"] == "gzip"
    decoded = json.loads(gzip.decompress(requests_seen[1][2]).decode("utf-8"))
    assert decoded[0]["event"] == "http"

    # Partial failure details are logged
    assert "field limit exceeded" in caplog.text


@pytest.mark.asyncio
async def test_trace_id_available_during_request_and_supports_traceparent(monkeypatch):
    fake = _FakeAxiomClient()
    monkeypatch.setattr(wide_events, "get_axiom_client", lambda: fake)
    seen_during_request: dict[str, str | None] = {}

    async def handler(req: Request) -> Response:
        seen_during_request["event_trace"] = req.state.wide_event.get("trace_id")
        seen_during_request["state_trace"] = getattr(req.state, "trace_id", None)
        seen_during_request["ctx_trace"] = get_current_trace_id()
        return Response(status_code=200)

    trace_hex = "4bf92f3577b34da6a3ce929d0e0e4736"
    req = _make_request(
        headers=[(b"traceparent", f"00-{trace_hex}-00f067aa0ba902b7-01".encode())]
    )
    await _run_mw(req, handler)

    assert seen_during_request == {
        "event_trace": trace_hex,
        "state_trace": trace_hex,
        "ctx_trace": trace_hex,
    }
    assert get_current_trace_id() is None
    assert fake.events[0]["trace_id"] == trace_hex
    assert fake.events[0]["http"]["route"] == "/api/v1/expenses/{expense_id}"


def test_non_investment_query_params_avoid_field_explosion():
    req = _make_request(
        path="/api/v1/expenses",
        query="utm_source=google&random_probe_key=1&token=supersecret&limit=10",
    )
    ctx = _http_context(req)
    assert "query_params" not in ctx
    assert ctx["query_params_count"] == 4
    assert "supersecret" not in ctx["query_string"]
    assert "token=%5BREDACTED%5D" in ctx["query_string"]
    assert "utm_source=google" in ctx["query_string"]
    assert ctx["url"] == "https://api.test/api/v1/expenses"


@pytest.mark.asyncio
async def test_db_query_metrics_attached_to_wide_event(monkeypatch):
    fake = _FakeAxiomClient()
    monkeypatch.setattr(wide_events, "get_axiom_client", lambda: fake)

    async def handler(_req: Request) -> Response:
        record_db_query(4.2, "SELECT users")
        record_db_query(18.7, "SELECT expenses")
        record_db_query(2.1, "SELECT categories")
        return Response(status_code=200)

    await _run_mw(_make_request(), handler)

    db_block = fake.events[0]["db"]
    assert db_block == {
        "query_count": 3,
        "total_ms": 25.0,
        "slowest_ms": 18.7,
        "slowest_op": "SELECT expenses",
    }


def test_summarize_sql_extracts_verb_and_table_without_values():
    assert _summarize_sql("SELECT * FROM expenses WHERE note = 'secret'") == "SELECT expenses"
    assert _summarize_sql('INSERT INTO "transactions" (amount) VALUES (999)') == "INSERT transactions"
    assert _summarize_sql("UPDATE users SET email = 'a@b.com'") == "UPDATE users"
    assert _summarize_sql("DELETE FROM holdings WHERE id = 1") == "DELETE holdings"
    assert "secret" not in _summarize_sql("SELECT * FROM expenses WHERE note = 'secret'")


@pytest.mark.asyncio
async def test_enrich_error_redacts_investment_messages(monkeypatch):
    fake = _FakeAxiomClient()
    monkeypatch.setattr(wide_events, "get_axiom_client", lambda: fake)

    async def regular_handler(req: Request) -> Response:
        enrich_error(req, error_type="HTTPException", message="Expense not found")
        return Response(status_code=404)

    async def inv_handler(req: Request) -> Response:
        enrich_error(req, error_type="HTTPException", message="secret=999")
        return Response(status_code=404)

    await _run_mw(_make_request("/api/v1/expenses/1"), regular_handler)
    await _run_mw(_make_request("/api/v1/investments/assets/1"), inv_handler)

    assert fake.events[0]["error"] == {
        "type": "HTTPException",
        "message": "Expense not found",
    }
    assert fake.events[1]["error"] == {"type": "HTTPException"}
    assert "secret=999" not in str(fake.events[1])


@pytest.mark.asyncio
async def test_worker_telemetry_tracks_success_skip_and_error(monkeypatch):
    emitted: list[tuple[dict, str | None]] = []

    async def _capture(event: dict, dataset: str | None = None) -> None:
        emitted.append((event, dataset))

    monkeypatch.setattr(worker_telemetry, "log_event", _capture)
    monkeypatch.setattr(worker_telemetry.settings, "AXIOM_WORKERS_DATASET", "backend-workers")

    async with track_worker_job("recurring_worker", "generate_due_batch") as job:
        job.set_counts(processed=5, succeeded=4, failed=1)

    async with track_worker_job("recurring_worker", "idle_tick") as job:
        job.skip_emit = True

    with pytest.raises(ValueError, match="boom"):
        async with track_worker_job("export_worker", "process_export", job_id=99):
            raise ValueError("boom")

    assert len(emitted) == 2
    assert emitted[0][1] == "backend-workers"
    assert emitted[0][0]["outcome"] == "partial_failure"
    assert emitted[0][0]["counts"] == {"processed": 5, "succeeded": 4, "failed": 1}

    assert emitted[1][0]["outcome"] == "error"
    assert emitted[1][0]["job_id"] == "99"
    assert emitted[1][0]["error"]["type"] == "ValueError"


def test_wide_events_middleware_is_outermost():
    from app.main import app as fastapi_app

    assert fastapi_app.user_middleware[0].cls is WideEventsMiddleware


def test_axiom_enabled_respects_explicit_false():
    s_disabled = Settings(
        AXIOM_API_TOKEN="xaat-secret",
        AXIOM_ENABLED=False,
    )
    assert s_disabled.AXIOM_ENABLED is False

    s_auto = Settings(
        AXIOM_API_TOKEN="xaat-secret",
        AXIOM_ENABLED=None,
    )
    assert s_auto.AXIOM_ENABLED is True

    s_no_token = Settings(
        AXIOM_API_TOKEN=None,
        AXIOM_ENABLED=True,
    )
    assert s_no_token.AXIOM_ENABLED is False
