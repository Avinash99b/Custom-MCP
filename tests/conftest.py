"""Shared fixtures: temporary-directory SQLite state store, settings and app."""

from __future__ import annotations

import io
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from starlette.applications import Starlette

from custom_mcp.auth.sessions import SessionService
from custom_mcp.config import Settings
from custom_mcp.logging import JsonFormatter
from custom_mcp.main import create_app
from custom_mcp.storage.state import AsyncStateStore, StateStore, create_state_store
from tests.helpers import TEST_DASHBOARD_PASS, JsonLogCapture, build_env


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.from_env(build_env(DATA_DIR=str(tmp_path / "data")))


@pytest.fixture
def state_sync(settings: Settings) -> Iterator[StateStore]:
    store = create_state_store(
        settings.DATA_DIR,
        master_key=settings.CREDENTIALS_MASTER_KEY,
        result_max_bytes=settings.RESULT_TOTAL_MAX_MB * 1024 * 1024,
    )
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def state_async(state_sync: StateStore) -> AsyncStateStore:
    return AsyncStateStore(state_sync)


@pytest.fixture
def sessions(settings: Settings, state_async: AsyncStateStore) -> SessionService:
    return SessionService(
        state_async,
        ttl_seconds=settings.session_ttl_seconds,
        cookie_secure=settings.COOKIE_SECURE,
    )


@pytest.fixture
def app(settings: Settings, state_async: AsyncStateStore, state_sync: StateStore) -> Starlette:
    return create_app(settings=settings, state_async=state_async, state_sync=state_sync)


@pytest_asyncio.fixture
async def client(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example.com") as http:
        yield http


@pytest.fixture
def secret() -> str:
    return TEST_DASHBOARD_PASS


@pytest.fixture
def json_logs() -> Iterator[JsonLogCapture]:
    """Capture ``custom_mcp.*`` log records as JSON lines via a StreamHandler."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("custom_mcp")
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield JsonLogCapture(stream)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
