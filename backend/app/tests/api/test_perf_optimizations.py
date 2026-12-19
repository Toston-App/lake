"""Regression tests for performance optimizations (non-blocking Axiom + vectorized process_data)."""

import asyncio
import json

import pytest

from app.process_data.process import get_df
from app.utilities.axiom import AxiomClient


@pytest.mark.asyncio
async def test_axiom_enqueue_is_non_blocking_and_bounded():
    client = AxiomClient(dataset="test", api_token="tok", batch_size=2, enabled=True)
    client._max_pending_flushes = 2
    sent_batches = []
    gate = asyncio.Event()

    async def slow_send(events):
        await gate.wait()
        sent_batches.append(events)

    client._send_batch = slow_send  # type: ignore[method-assign]

    # Enqueue 3 full batches while sends are blocked: only 2 tasks should spawn (3rd shed)
    for i in range(6):
        client.enqueue({"msg": i})

    assert len(client._buffer) == 0
    assert len(client._pending_tasks) == 2

    gate.set()
    await asyncio.gather(*list(client._pending_tasks))
    assert len(sent_batches) == 2
    assert len(client._pending_tasks) == 0


def test_get_df_unmapped_income_produces_none_not_nan():
    """Unmapped subcategory/category must yield Python None, never float('nan') (breaks JSON)."""
    categories = [
        {
            "id": 1,
            "name": "Food",
            "color": "#ff0000",
            "subcategories": [{"id": 10, "name": "Groceries", "category_id": 1}],
        }
    ]
    incomes = [
        {
            "id": 1,
            "amount": 100.0,
            "date": "2026-11-01",
            "account_id": 1,
            "subcategory_id": None,
            "place_id": None,
            "owner_id": 1,
        }
    ]
    expenses = [
        {
            "id": 2,
            "amount": 50.0,
            "date": "2026-11-01",
            "account_id": 1,
            "category_id": None,
            "subcategory_id": None,
            "place_id": None,
            "owner_id": 1,
        }
    ]
    dfs = get_df(expenses, incomes, [], [{"id": 1, "name": "Cash"}], [], categories)

    inc_color = dfs["incomes"]["category_color"].iloc[0]
    exp_color = dfs["expenses"]["category_color"].iloc[0]
    assert inc_color is None
    assert exp_color is None
    # Strict JSON serialization (allow_nan=False, matching Starlette JSONResponse) must succeed
    json.dumps({"inc_color": inc_color, "exp_color": exp_color}, allow_nan=False)
