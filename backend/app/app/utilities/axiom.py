"""
Axiom logging client with support for wide events pattern.
Based on principles from https://loggingsucks.com/
"""

import asyncio
import gzip
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class AxiomClient:
    """
    Client for sending structured logs to Axiom.co.

    Implements async batching, gzip compression, bounded background flushes,
    transient retries, and optional multi-dataset routing.
    """

    def __init__(
        self,
        dataset: str,
        api_token: str,
        batch_size: int = 100,
        flush_interval: float = 5.0,
        enabled: bool = True,
        max_retries: int = 2,
    ):
        self.dataset = dataset
        self.api_token = api_token
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.enabled = enabled
        self.max_retries = max_retries

        self.base_url = "https://api.axiom.co/v1"
        self.ingest_url = self._ingest_url(dataset)

        self._buffer: List[Dict[str, Any]] = []
        self._extra_buffers: Dict[str, List[Dict[str, Any]]] = {}
        self._flush_task: Optional[asyncio.Task] = None
        self._pending_tasks: set[asyncio.Task] = set()
        self._max_pending_flushes = 8
        self._dropped_batches = 0
        self._client: Optional[httpx.AsyncClient] = None

        if not enabled:
            logger.info("Axiom logging is disabled")

    def _ingest_url(self, dataset: str) -> str:
        return f"{self.base_url}/datasets/{dataset}/ingest"

    async def start(self):
        """Initialize the HTTP client and start the flush task."""
        if not self.enabled:
            return

        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self.api_token}",
                "Content-Type": "application/json",
            },
            timeout=10.0,
        )

        # Start background flush task
        self._flush_task = asyncio.create_task(self._periodic_flush())

    async def stop(self):
        """Flush remaining events and cleanup."""
        if not self.enabled:
            return

        # Cancel the flush task
        if self._flush_task:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass

        # Flush any remaining events and wait for in-flight batches
        await self.flush()
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

        # Close the HTTP client
        if self._client:
            await self._client.aclose()

    def _schedule_send(
        self, events: List[Dict[str, Any]], dataset: Optional[str] = None
    ) -> None:
        if len(self._pending_tasks) >= self._max_pending_flushes:
            # Shed telemetry load rather than accumulating unbounded tasks during Axiom outages.
            self._dropped_batches += 1
            logger.warning(
                "Axiom backpressure: shedding batch of %d events (total dropped batches: %d)",
                len(events),
                self._dropped_batches,
            )
            return
        try:
            loop = asyncio.get_running_loop()
            coro = (
                self._send_batch(events)
                if dataset is None or dataset == self.dataset
                else self._send_batch(events, dataset=dataset)
            )
            task = loop.create_task(coro)
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
        except RuntimeError:
            # No running event loop; drop gracefully
            pass

    def enqueue(
        self, event: Dict[str, Any], dataset: Optional[str] = None
    ) -> None:
        """Non-blocking O(1) enqueue of an event onto the buffer.

        Never blocks the HTTP request path on network I/O or lock contention.
        When the buffer reaches `batch_size`, the batch is swapped out and
        flushed in a background asyncio task.
        """
        if not self.enabled:
            print(json.dumps(event, default=str))
            return

        if "_time" not in event:
            event["_time"] = _utc_iso()

        if dataset is None or dataset == self.dataset:
            self._buffer.append(event)
            if len(self._buffer) >= self.batch_size:
                events = self._buffer
                self._buffer = []
                self._schedule_send(events)
        else:
            buf = self._extra_buffers.setdefault(dataset, [])
            buf.append(event)
            if len(buf) >= self.batch_size:
                self._extra_buffers[dataset] = []
                self._schedule_send(buf, dataset=dataset)

    async def log(
        self, event: Dict[str, Any], dataset: Optional[str] = None
    ) -> None:
        """Add an event to the buffer without blocking on network I/O."""
        self.enqueue(event, dataset=dataset)

    async def flush(self) -> None:
        """Manually flush all buffered events across all datasets."""
        if not self.enabled:
            return

        if self._buffer:
            events = self._buffer
            self._buffer = []
            await self._send_batch(events)

        if self._extra_buffers:
            extra = self._extra_buffers
            self._extra_buffers = {}
            for target_dataset, events in extra.items():
                if events:
                    await self._send_batch(events, dataset=target_dataset)

    async def _send_batch(
        self, events: List[Dict[str, Any]], dataset: Optional[str] = None
    ) -> None:
        """Send a gzipped batch of events to Axiom with retries on transient errors."""
        if not events or not self._client:
            return

        target_dataset = dataset or self.dataset
        url = (
            self.ingest_url
            if target_dataset == self.dataset
            else self._ingest_url(target_dataset)
        )

        # default=str so one non-JSON value (date, Decimal, enum) can't
        # make the whole batch fail to serialize and get dropped.
        payload = gzip.compress(json.dumps(events, default=str).encode("utf-8"))
        headers = {"Content-Encoding": "gzip"}

        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                response = await self._client.post(
                    url,
                    content=payload,
                    headers=headers,
                )

                if response.status_code == 200:
                    result = response.json()
                    ingested = result.get("ingested", 0)
                    failed = result.get("failed", 0)

                    if failed > 0:
                        failures = result.get("failures") or []
                        sample = failures[:3]
                        logger.warning(
                            "Axiom [%s]: %d ingested, %d failed. Sample failures: %s",
                            target_dataset,
                            ingested,
                            failed,
                            sample,
                        )
                    return

                if (
                    response.status_code in _RETRYABLE_STATUS_CODES
                    and attempt < attempts - 1
                ):
                    backoff = 0.5 * (2**attempt)
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            backoff = min(float(retry_after), 5.0)
                        except ValueError:
                            pass
                    await asyncio.sleep(backoff)
                    continue

                logger.error(
                    "Failed to send %d events to Axiom [%s]: %s - %s",
                    len(events),
                    target_dataset,
                    response.status_code,
                    response.text[:500],
                )
                return

            except (httpx.TimeoutException, httpx.TransportError) as e:
                if attempt < attempts - 1:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                logger.error(
                    "Transport error sending %d events to Axiom [%s]: %s",
                    len(events),
                    target_dataset,
                    e,
                )
                return
            except Exception as e:
                logger.error(
                    "Error sending events to Axiom [%s]: %s", target_dataset, e
                )
                return

    async def _periodic_flush(self) -> None:
        """Background task that flushes buffer periodically."""
        while True:
            try:
                await asyncio.sleep(self.flush_interval)
                await self.flush()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in Axiom periodic flush: %s", e)


# Global singleton instance
_axiom_client: Optional[AxiomClient] = None


def initialize_axiom(
    dataset: str,
    api_token: str,
    batch_size: int = 100,
    flush_interval: float = 5.0,
    enabled: bool = True,
) -> AxiomClient:
    """Initialize the global Axiom client."""
    global _axiom_client

    _axiom_client = AxiomClient(
        dataset=dataset,
        api_token=api_token,
        batch_size=batch_size,
        flush_interval=flush_interval,
        enabled=enabled,
    )

    return _axiom_client


def get_axiom_client() -> Optional[AxiomClient]:
    """Get the global Axiom client instance."""
    return _axiom_client


async def log_event(
    event: Dict[str, Any], dataset: Optional[str] = None
) -> None:
    """Convenience function to log an event using the global client."""
    if _axiom_client:
        await _axiom_client.log(event, dataset=dataset)
