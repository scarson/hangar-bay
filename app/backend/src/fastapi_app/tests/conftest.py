import asyncio
from typing import AsyncGenerator, Generator

from sqlalchemy import text


import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
    AsyncEngine,
    AsyncConnection,
)


from fastapi_app.main import app as real_app
from fastapi_app.db import get_db
from fastapi_app.db import Base
from datetime import datetime, timedelta, timezone

from fastapi_app.core.config import settings
from fastapi_app.core import session as sess
from fastapi_app.models import User
from fastapi_app.models.contracts import Contract, ContractItem
from fastapi_app.tests.marker_guards import forbid_vcr_on_app_client_tests

# Use a separate, real Postgres database for testing to match production.
# This ensures that tests run against the same database engine as the live application.
# The URL is loaded from the DATABASE_URL_TESTS environment variable.
if not settings.DATABASE_URL_TESTS:
    raise ValueError("DATABASE_URL_TESTS environment variable must be set for testing")

TEST_DATABASE_URL = str(settings.DATABASE_URL_TESTS)


# --- Collection Guards ---


def pytest_collection_modifyitems(items):
    forbid_vcr_on_app_client_tests(items)


# --- Database Fixtures ---


# --- Database Fixtures (Authoritative Pattern) ---
# The following fixture implements the authoritative pattern for SQLAlchemy 2.0
# and pytest-asyncio in strict mode. It ensures maximum test isolation at the
# cost of performance, as the engine and tables are created and destroyed
# for each test function.

@pytest_asyncio.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Provides a clean database session for each test function.

    This fixture implements the recommended pattern for testing with SQLAlchemy 2.0
    and pytest-asyncio in strict mode. It ensures complete test isolation by:
    1.  Creating a new engine and tables for each test function, bound to the
        test's specific event loop.
    2.  Dropping those tables afterwards. The session is not wrapped in a
        transaction, so code under test may commit and keep using it.
    """
    # Create a new engine for each test function, ensuring it's bound to the
    # correct event loop.
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)

    # Drop all tables to ensure a clean state, in case a previous test failed
    # during teardown.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    # Create all tables fresh for the test.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as session:
        yield session
        # Writes rows a test added but never flushed, so an invalid one fails its test.
        await session.commit()

    # Drop all tables after the test is done.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    # Dispose of the engine to release connections.
    await engine.dispose()


# --- Application and Client Fixtures ---

@pytest.fixture(scope="function")
def test_app(db_session: AsyncSession) -> Generator[FastAPI, None, None]:
    """
    Function-scoped fixture to create a new app instance for each test,
    with the database dependency overridden to use the test session.
    """
    # Override the get_db dependency to use our test database session
    real_app.dependency_overrides[get_db] = lambda: db_session
    yield real_app
    # Clean up overrides after the test
    real_app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def client(test_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    """
    Function-scoped fixture to get an HTTPX client for making API requests.
    """
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

# Note: The `httpx_mock` and `vcr` fixtures are provided automatically by their
# respective pytest plugins (`pytest-httpx` and `pytest-vcr`).
# Tests can simply request them as arguments or use the appropriate markers.


@pytest_asyncio.fixture(scope="function")
async def setup_contracts(db_session: AsyncSession):
    """Fixture to populate the DB with a diverse set of contracts for testing.

    Every column set below is one ingestion writes, so a test built on this fixture
    exercises the feature rather than only the query binding (TEST-18). ``runs`` in
    particular comes from ESI's public contract-items route and is written by
    ``background_aggregation._fetch_item_rows``; the neighbouring ``raw_quantity``
    belongs to the authenticated character/corporation routes, stays NULL under
    public ingestion, and is therefore read by nothing here.

    ``start_location_system_id`` is populated here and matches production: ingestion
    resolves NPC stations through /universe/stations/, and 60003760 really does sit in
    30000142. Contracts in player-owned structures still carry NULL — the shape these
    fixtures do not exercise.

    ``is_blueprint_copy`` is deliberately None rather than False on the non-copy
    items: ESI sends the flag only when an item IS a copy, so True-or-NULL is the
    real production shape and False is a shape that cannot occur.
    """
    contracts_data = [
        # Contract 1: Standard ship sale (Tristan)
        Contract(
            contract_id=101, title="Tristan for Sale", price=1_000_000, collateral=0, status="outstanding", type="item_exchange",
            issuer_id=1, issuer_corporation_id=101, start_location_id=60003760, start_location_system_id=30000142, start_location_region_id=10000002,
            for_corporation=False, date_issued=datetime.now(timezone.utc), date_expired=datetime.now(timezone.utc) + timedelta(days=7),
            items=[
                ContractItem(record_id=1011, type_id=587, type_name="Tristan", quantity=1, is_included=True, is_singleton=False, is_blueprint_copy=None)
            ]
        ),
        # Contract 2: BPC auction (Caracal) with specific runs for testing
        Contract(
            contract_id=102, title="Caracal BPC Auction", price=5_000_000, collateral=1_000_000, status="outstanding", type="auction",
            issuer_id=2, issuer_corporation_id=102, start_location_id=60003760, start_location_system_id=30000142, start_location_region_id=10000002,
            for_corporation=True, date_issued=datetime.now(timezone.utc), date_expired=datetime.now(timezone.utc) + timedelta(days=3),
            items=[
                ContractItem(record_id=1021, type_id=621, type_name="Caracal Blueprint", quantity=1, is_included=True, is_singleton=True, is_blueprint_copy=True, runs=10)
            ]
        ),
        # Contract 3: Multi-item contract in a different region (Venture, Tristan)
        Contract(
            contract_id=103, title="Mining Starter Pack", price=2_500_000, collateral=500_000, status="outstanding", type="item_exchange",
            issuer_id=3, issuer_corporation_id=103, start_location_id=60008494, start_location_system_id=30002187, start_location_region_id=10000020,
            for_corporation=False, date_issued=datetime.now(timezone.utc), date_expired=datetime.now(timezone.utc) + timedelta(days=14),
            items=[
                ContractItem(record_id=1031, type_id=17480, type_name="Venture", quantity=1, is_included=True, is_singleton=False, is_blueprint_copy=None),
                ContractItem(record_id=1032, type_id=587, type_name="Tristan", quantity=1, is_included=True, is_singleton=False, is_blueprint_copy=None)
            ]
        ),
        # Contract 4: High-price, high-collateral contract (Rokh)
        Contract(
            contract_id=104, title="Battleship Rokh", price=200_000_000, collateral=100_000_000, status="outstanding", type="item_exchange",
            issuer_id=4, issuer_corporation_id=104, start_location_id=60003760, start_location_system_id=30000142, start_location_region_id=10000002,
            for_corporation=False, date_issued=datetime.now(timezone.utc), date_expired=datetime.now(timezone.utc) + timedelta(days=7),
            items=[
                ContractItem(record_id=1041, type_id=24698, type_name="Rokh", quantity=1, is_included=True, is_singleton=False, is_blueprint_copy=None)
            ]
        ),
    ]
    db_session.add_all(contracts_data)
    await db_session.flush()  # Use flush to send data within the test's transaction
    return contracts_data


import httpx
import pytest_asyncio
from pydantic import SecretStr
from cryptography.fernet import Fernet

from fastapi_app.tests.fake_redis import FakeRedis


@pytest_asyncio.fixture(scope="function")
async def auth_client(db_session, httpx_mock):
    """HTTP client over real_app with the auth routers mounted, app.state wired, and get_db overridden.
    Does NOT configure SSO settings — use the `configured_sso` fixture for happy-path flow tests.
    Depends on httpx_mock STRUCTURALLY: pytest-httpx patches the async transport class,
    so app.state.http_client can never reach the real network in ANY auth test — an
    un-mocked token POST fails loudly instead of leaving the process. (The outer
    ASGITransport client is a different transport class and is unaffected.) Tests
    that need token responses request httpx_mock themselves and get the same instance."""
    from fastapi_app.main import app as real_app
    from fastapi_app.db import get_db as get_db_dep

    fake = FakeRedis()
    real_app.state.redis = fake
    real_app.state.http_client = httpx.AsyncClient(base_url="http://sso.test")  # pytest-httpx intercepts this
    real_app.dependency_overrides[get_db_dep] = lambda: db_session

    transport = httpx.ASGITransport(app=real_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        client.fake_redis = fake     # expose to tests for state/session assertions
        yield client

    await real_app.state.http_client.aclose()
    del real_app.state.redis
    del real_app.state.http_client
    real_app.dependency_overrides.clear()


@pytest.fixture
def configured_sso(monkeypatch):
    """Configure the settings singleton for a working SSO flow. (Plain pytest fixture —
    it is synchronous; pytest_asyncio.fixture is reserved for the async auth_client.)"""
    from fastapi_app.core.config import settings
    monkeypatch.setattr(settings, "ESI_CLIENT_ID", "test-client")
    monkeypatch.setattr(settings, "ESI_CLIENT_SECRET", SecretStr("test-secret"))
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    return settings


async def login_as(auth_client, db_session, *, character_id, character_name, owner_hash):
    """Insert a real User, mint a server-side session pointing at its users.id, and set the
    session cookie on auth_client. OVERWRITES the client cookie, so cross-user tests either
    capture each user's sid before switching or accept that the last login_as wins. Returns
    the User (for FK'd-row arrangement and assertions)."""
    user = User(character_id=character_id, character_name=character_name, owner_hash=owner_hash)
    db_session.add(user)
    await db_session.flush()  # populates user.id (the FK target for M3 tables)
    sid = await sess.create_session(
        auth_client.fake_redis,
        user_id=user.id, character_id=user.character_id, character_name=user.character_name,
        owner_hash=user.owner_hash,
    )
    auth_client.cookies.set(settings.SESSION_COOKIE_NAME, sid)
    return user


@pytest_asyncio.fixture
async def authed_user(auth_client, db_session):
    """The canonical authenticated M3 caller: a real User row + a real session, returned as
    (user, auth_client). Use for happy-path and single-user CRUD tests; use login_as for the
    second identity in cross-user isolation tests."""
    user = await login_as(
        auth_client, db_session,
        character_id=91000001, character_name="Sesta Hound", owner_hash="OWN1",
    )
    return user, auth_client


@pytest.fixture(scope="session")
def blank_migrated_sync_connection():
    """Create a disposable database, run `alembic upgrade head` against it via env.py's
    injected-connection path (the house pattern), and yield a sync connection for
    migration<->metadata comparison. Owns the full DB lifecycle (no shared helper exists)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    base_url = make_url(str(settings.DATABASE_URL_TESTS)).set(drivername="postgresql+psycopg2")
    equiv_url = base_url.set(database="m4_equiv_check")
    admin = create_engine(base_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS m4_equiv_check WITH (FORCE)"))  # tolerate a prior failed run
        conn.execute(text("CREATE DATABASE m4_equiv_check"))
    engine = create_engine(equiv_url)
    try:
        with engine.connect() as conn:
            cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.commit()
            yield conn
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text("DROP DATABASE IF EXISTS m4_equiv_check WITH (FORCE)"))
        admin.dispose()


@pytest_asyncio.fixture
async def committed_sessions():
    """A session factory over a real engine whose commits are real.

    db_session wraps the whole test in one transaction, which hides everything that depends
    on commit boundaries: what another connection sees, row locks, and whether a connection
    is held. Tables are dropped on both sides of the test, so nothing leaks into the next.
    `committed_sessions.kw["bind"]` is the engine.
    """
    engine = create_async_engine(TEST_DATABASE_URL, hide_parameters=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
