import os
from collections.abc import AsyncGenerator, Callable
from urllib.parse import urlparse

import pytest
from httpx import ASGITransport, AsyncClient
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

TEST_DATABASE_URL = normalize_database_url(TEST_DATABASE_URL)
from app.main import app  # noqa: E402

test_engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True, poolclass=NullPool)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture(scope="session", autouse=True)
async def create_schema() -> AsyncGenerator[None, None]:
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield
    from app.db.session import engine as app_engine

    await app_engine.dispose()
    await test_engine.dispose()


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
