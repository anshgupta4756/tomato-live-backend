import os
from collections.abc import AsyncGenerator, Callable
from urllib.parse import urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import normalize_database_url
from app.core.security import create_access_token
from app.db.base import Base

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    raise RuntimeError("TEST_DATABASE_URL must be set and name must contain 'test'")

if "test" not in (urlparse(TEST_DATABASE_URL).path.lower()):
    raise RuntimeError("TEST_DATABASE_URL database name must contain 'test'")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

TEST_REDIS_URL = os.getenv("TEST_REDIS_URL")
if not TEST_REDIS_URL:
    raise RuntimeError("TEST_REDIS_URL must point at an isolated test Redis database")
redis_url = urlparse(TEST_REDIS_URL)
redis_database = redis_url.path.strip("/").lower()
if not ("test" in redis_database or redis_database.isdigit() and int(redis_database) >= 10):
    raise RuntimeError("TEST_REDIS_URL must use a test-named database or Redis database >= 10")
os.environ["REDIS_URL"] = TEST_REDIS_URL

TEST_DATABASE_URL = normalize_database_url(TEST_DATABASE_URL)
from app.db.session import engine as app_engine  # noqa: E402
from app.main import app  # noqa: E402

test_engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True, poolclass=NullPool)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture(autouse=True)
async def create_schema() -> AsyncGenerator[None, None]:
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield


@pytest.fixture(autouse=True)
async def flush_test_redis() -> AsyncGenerator[None, None]:
    from app.services.locations import close_redis_client

    await close_redis_client()
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    await client.flushdb()
    yield
    await close_redis_client()
    await client.flushdb()
    await client.aclose()


@pytest.fixture(autouse=True)
async def truncate_tables() -> AsyncGenerator[None, None]:
    async with test_engine.begin() as connection:
        names = list(Base.metadata.tables)
        if names:
            await connection.execute(
                text(f"TRUNCATE TABLE {', '.join(names)} RESTART IDENTITY CASCADE")
            )
    yield
    async with test_engine.begin() as connection:
        names = list(Base.metadata.tables)
        if names:
            await connection.execute(
                text(f"TRUNCATE TABLE {', '.join(names)} RESTART IDENTITY CASCADE")
            )


@pytest.fixture(autouse=True)
async def dispose_app_engine() -> AsyncGenerator[None, None]:
    yield
    await app_engine.dispose()


@pytest.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as value:
        yield value


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
def mint_token() -> Callable[[str, str], str]:
    return lambda user_id, role: create_access_token(user_id, role)
