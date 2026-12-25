"""Load-test harness.

The container run recorded in docs/LOAD_TEST.md drives a real app in a
512 MB / 0.2 CPU Docker container. This in-process smoke test exercises
concurrent API/health traffic during the normal suite.
"""

from __future__ import annotations

import asyncio

import httpx
from tests.helpers import TEST_SECRET


async def test_load_smoke(client: httpx.AsyncClient) -> None:
    headers = {"Authorization": f"Bearer {TEST_SECRET}"}

    async def one(index: int) -> int:
        if index % 2:
            response = await client.get("/api/plugins", headers=headers)
            return response.status_code
        response = await client.get("/healthz")
        return response.status_code

    results = await asyncio.gather(*(one(index) for index in range(100)))
    assert all(code in (200, 401) for code in results)
