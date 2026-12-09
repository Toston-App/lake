"""
Axiom logging client with support for wide events pattern
Based on principles from https://loggingsucks.com/
"""

import asyncio
import json
import os
import time
from typing import Any, Dict, List, Optional
from datetime import datetime
import httpx


class AxiomClient:
    """
    Client for sending structured logs to Axiom.co

    Implements batching and async sending for performance.
    """

    def __init__(
        self,
        dataset: str,
        api_token: str,
        batch_size: int = 100,
        flush_interval: float = 5.0,
        enabled: bool = True
    ):
        self.dataset = dataset
        self.api_token = api_token
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.enabled = enabled

        self.base_url = "https://api.axiom.co/v1"
        self.ingest_url = f"{self.base_url}/datasets/{dataset}/ingest"

        self._buffer: List[Dict[str, Any]] = []
        self._flush_task: Optional[asyncio.Task] = None
        self._pending_tasks: set[asyncio.Task] = set()
        self._max_pending_flushes = 8
        self._client: Optional[httpx.AsyncClient] = None

        if not enabled:
            print("⚠️  Axiom logging is disabled")

    async def start(self):
        """Initialize the HTTP client and start the flush task"""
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
        """Flush remaining events and cleanup"""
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

    def enqueue(self, event: Dict[str, Any]) -> None:
        """Non-blocking O(1) enqueue of an event onto the buffer.

        Never blocks the HTTP request path on network I/O or lock contention.
        When the buffer reaches `batch_size`, the batch is swapped out and
        flushed in a background asyncio task.
        """
        if not self.enabled:
            print(json.dumps(event, default=str))
            return

        if "_time" not in event:
            event["_time"] = datetime.utcnow().isoformat() + "Z"

        self._buffer.append(event)

        if len(self._buffer) >= self.batch_size:
            events = self._buffer
            self._buffer = []
            if len(self._pending_tasks) >= self._max_pending_flushes:
                # Shed telemetry load rather than accumulating unbounded tasks during Axiom outages.
                return
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self._send_batch(events))
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)
            except RuntimeError:
                # No running event loop; drop gracefully
                pass

    async def log(self, event: Dict[str, Any]) -> None:
        """Add an event to the buffer without blocking on network I/O."""
        self.enqueue(event)

    async def flush(self) -> None:
        """Manually flush all buffered events"""
        if not self.enabled or not self._buffer:
            return

        events = self._buffer
        self._buffer = []
        await self._send_batch(events)

    async def _send_batch(self, events: List[Dict[str, Any]]) -> None:
        """Send a batch of events to Axiom without holding any lock."""
        if not events or not self._client:
            return

        try:
            # default=str so one non-JSON value (date, Decimal, enum) can't
            # make the whole batch fail to serialize and get dropped.
            response = await self._client.post(
                self.ingest_url,
                content=json.dumps(events, default=str),
            )

            if response.status_code == 200:
                result = response.json()
                ingested = result.get("ingested", 0)
                failed = result.get("failed", 0)

                if failed > 0:
                    print(f"⚠️  Axiom: {ingested} events ingested, {failed} failed")
            else:
                print(f"❌ Failed to send events to Axiom: {response.status_code} - {response.text}")

        except Exception as e:
            print(f"❌ Error sending events to Axiom: {str(e)}")

    async def _periodic_flush(self) -> None:
        """Background task that flushes buffer periodically"""
        while True:
            try:
                await asyncio.sleep(self.flush_interval)
                await self.flush()
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"Error in periodic flush: {str(e)}")


# Global singleton instance
_axiom_client: Optional[AxiomClient] = None


def initialize_axiom(
    dataset: str,
    api_token: str,
    batch_size: int = 100,
    flush_interval: float = 5.0,
    enabled: bool = True
) -> AxiomClient:
    """Initialize the global Axiom client"""
    global _axiom_client

    _axiom_client = AxiomClient(
        dataset=dataset,
        api_token=api_token,
        batch_size=batch_size,
        flush_interval=flush_interval,
        enabled=enabled
    )

    return _axiom_client


def get_axiom_client() -> Optional[AxiomClient]:
    """Get the global Axiom client instance"""
    return _axiom_client


async def log_event(event: Dict[str, Any]) -> None:
    """Convenience function to log an event using the global client"""
    if _axiom_client:
        await _axiom_client.log(event)

