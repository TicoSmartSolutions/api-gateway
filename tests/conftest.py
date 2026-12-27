"""Fixtures shared by the gateway tests: settings, fake Redis, scripted upstreams and the app."""

import logging
from collections.abc import AsyncIterator, Callable, Iterator

import httpx
import pytest
from app.main import create_app
from app.settings import Settings
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI

from tests.support import LogCollector, UpstreamStub, gateway_client

type AppFactory = Callable[[Settings | None], FastAPI]


@pytest.fixture
def settings() -> Settings:
    """Default settings (no environment variable needed)."""

    return Settings.from_environ({})


@pytest.fixture
def redis_server() -> FakeServer:
    """The in-memory Redis server (flip ``connected`` to simulate an outage)."""

    return FakeServer()


@pytest.fixture
def redis(redis_server: FakeServer) -> FakeRedis:
    """Async Redis client backed by the in-memory server."""

    return FakeRedis(server=redis_server)


@pytest.fixture
def upstream() -> UpstreamStub:
    """The scripted upstream APIs."""

    return UpstreamStub()


@pytest.fixture
def log_lines() -> Iterator[LogCollector]:
    """Collects the gateway log lines (DEBUG and up) with the context of each one."""

    collector = LogCollector()
    gateway_logger = logging.getLogger("api_gateway")
    previous_level = gateway_logger.level
    gateway_logger.setLevel(logging.DEBUG)
    gateway_logger.addHandler(collector)
    yield collector
    gateway_logger.removeHandler(collector)
    gateway_logger.setLevel(previous_level)


@pytest.fixture
def make_app(redis: FakeRedis, upstream: UpstreamStub, settings: Settings) -> AppFactory:
    """Builds a gateway application wired to the fake Redis and the scripted upstreams."""

    def factory(custom_settings: Settings | None = None) -> FastAPI:
        return create_app(
            settings=custom_settings or settings,
            redis_client=redis,
            http_transport=upstream.transport,
        )

    return factory


@pytest.fixture
def app(make_app: AppFactory) -> FastAPI:
    """Gateway application with the default settings."""

    return make_app(None)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Client of the gateway (the application lifespan is running)."""

    async with gateway_client(app) as gateway:
        yield gateway
