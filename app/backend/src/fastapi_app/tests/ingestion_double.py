# ABOUTME: Doubles and helpers for tests that drive contract discovery and item enrichment.
# ABOUTME: ESI is replaced at the HTTP boundary; the client, services and database are real.
import asyncio
import json
import logging
import re
from collections.abc import Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi_app.core.esi_client_class import ESIClient
from fastapi_app.core.esi_governor import EsiGovernor, Lane
from fastapi_app.models.contracts import Contract, ContractItem
from fastapi_app.services import (
    background_aggregation,
    contract_enrichment,
    ingestion_backlog,
    job_lock,
    watchlist_matcher,
)
from fastapi_app.services.background_aggregation import ContractAggregationService
from fastapi_app.services.contract_enrichment import ContractEnrichmentService
from fastapi_app.services.contract_service import still_listed_by_esi
from fastapi_app.tests.clock_double import Clock
from fastapi_app.tests.conftest import TEST_DATABASE_URL
from fastapi_app.tests.lock_double import FakeLockRedis

# Every module through which the two jobs open a database session of their own.
SESSION_USERS = (
    background_aggregation,
    contract_enrichment,
    ingestion_backlog,
    watchlist_matcher,
)


def ingestion_settings(regions: Iterable[int] = (10000002,)) -> MagicMock:
    """The settings both jobs read, without the limit development puts on a sweep."""
    settings = MagicMock()
    settings.AGGREGATION_REGION_IDS = list(regions)
    settings.AGGREGATION_DEV_CONTRACT_LIMIT = 0
    return settings


class _SessionsWithin:
    """An AsyncSessionLocal whose sessions are all one test's own open session.

    A transaction becomes a savepoint, so a service's commits and rollbacks do what they
    should while the test's transaction stays open around them.
    """

    def __init__(self, db_session: AsyncSession):
        self._db_session = db_session

    @asynccontextmanager
    async def __call__(self):
        yield self._db_session

    @asynccontextmanager
    async def begin(self):
        async with self._db_session.begin_nested():
            yield self._db_session


class Ingestion:
    """Both ingestion jobs over one ESI client, run one after the other.

    Production gives each job a client of its own because their runs overlap. Here they
    never do, unless a test runs `discovery` and `enrichment` itself.
    """

    def __init__(self, esi_client, settings: MagicMock | None = None, matcher=None):
        self.esi_client = esi_client
        self.settings = settings or ingestion_settings()
        self.matcher = matcher or AsyncMock()
        self.write_lock = asyncio.Lock()
        self.discovery = ContractAggregationService(
            esi_client=esi_client, settings=self.settings, write_lock=self.write_lock
        )
        self.enrichment = ContractEnrichmentService(
            esi_client=esi_client,
            settings=self.settings,
            write_lock=self.write_lock,
            matcher=self.matcher,
        )

    async def run(self) -> None:
        """One run of each job, long enough after the last one that every retry is due."""
        await self.discovery.run_discovery()
        async with contract_enrichment.AsyncSessionLocal.begin() as db_session:
            await make_retries_due(db_session)
        await self.enrichment.run_enrichment()

    async def ingest(self, db_session: AsyncSession, contracts: list[dict]) -> int:
        """Store these contracts, then enrich all that are due, inside the test's transaction.

        Returns how many of the contracts were stored. Unlike run(), it lets errors out.
        """
        with patch.multiple(
            background_aggregation, AsyncSessionLocal=_SessionsWithin(db_session)
        ):
            rows = await self.discovery._look_up_contract_rows(contracts)
            await self.discovery._persist_contracts(db_session, rows)
        await make_retries_due(db_session)
        with patch.multiple(
            contract_enrichment, AsyncSessionLocal=_SessionsWithin(db_session)
        ):
            await self.enrichment._work_through_queue(
                contract_enrichment._EnrichmentRun(
                    started_at=datetime.now(timezone.utc)
                )
            )
        return len(rows)


async def make_retries_due(db_session: AsyncSession) -> None:
    """Let every contract's waiting time be over."""
    await db_session.execute(
        update(Contract)
        .where(Contract.next_item_fetch_at.is_not(None))
        .values(next_item_fetch_at=func.now() - timedelta(minutes=1))
    )


def ship_contract_dict(cid: int) -> dict:
    from datetime import datetime, timedelta, timezone

    # date_expired must stay in the FUTURE. The contracts list endpoint excludes expired
    # contracts, so a fixture pinned to a past date is invisible to any test that queries
    # over HTTP rather than reading rows directly — which is exactly how this helper's
    # original hardcoded 2026-07-08 expiry broke the is_bpc filter test the moment that
    # exclusion landed. Relative to now, so it cannot rot back into the past.
    live_expiry = datetime.now(timezone.utc) + timedelta(days=7)
    return {
        "contract_id": cid,
        "issuer_id": 1,
        "issuer_corporation_id": 1,
        "start_location_id": 60003760,
        "type": "item_exchange",
        "price": 1_000_000.0,
        "date_issued": "2026-07-01T00:00:00Z",
        "date_expired": live_expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "_hb_region_id": 10000002,
    }


def item_row(record_id: int, type_id: int) -> dict:
    return {
        "record_id": record_id,
        "type_id": type_id,
        "quantity": 1,
        "is_included": True,
    }


class EsiServer:
    """ESI at the HTTP boundary: a real `httpx` transport handler over static data.

    Everything above it — retries, pagination, the object cache, name resolution — is
    the production client's own code. `item_pages` maps a contract id to its pages,
    each either a list of rows or a callable taking the request, which returns an
    `httpx.Response` or raises a transport error. `regions` maps a region id to its
    single page of contracts, or to a callable taking the request.

    A request nobody serves raises, but the pipeline isolates most fetch failures by
    logging them, so a test must also assert the log it expects: see `loud_records`.
    """

    TYPES = {
        34: {"name": "Tritanium", "group_id": 18, "market_group_id": 1857},
        587: {"name": "Rifter", "group_id": 25, "market_group_id": 64},
    }
    GROUPS = {
        18: {"name": "Mineral", "category_id": 4},
        25: {"name": "Frigate", "category_id": 6},
    }
    CATEGORIES = {4: {"name": "Material"}, 6: {"name": "Ship"}}
    STATIONS = {
        60003760: {"name": "Jita IV - Moon 4", "system_id": 30000142},
        60003761: {"name": "Jita IV - Moon 5", "system_id": 30000142},
    }

    # What page 1 of a region names its generation by; every page of one list shares it.
    LAST_MODIFIED = "Tue, 22 Dec 2026 14:05:41 GMT"

    def __init__(
        self,
        item_pages: dict[int, list] | None = None,
        regions: dict[int, object] | None = None,
    ):
        self.item_pages = item_pages or {}
        self.regions = regions or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if (request.method, path) == ("POST", "/v3/universe/names/"):
            ids = json.loads(request.content)
            return httpx.Response(
                200, json=[{"id": i, "name": f"Name {i}"} for i in ids]
            )
        if match := re.fullmatch(r"/v1/contracts/public/items/(\d+)/", path):
            return self._item_page(request, int(match[1]))
        if match := re.fullmatch(r"/v1/contracts/public/(\d+)/", path):
            return self._region_page(request, int(match[1]))
        for pattern, objects in (
            (r"/v3/universe/types/(\d+)/", self.TYPES),
            (r"/v1/universe/groups/(\d+)/", self.GROUPS),
            (r"/v1/universe/categories/(\d+)/", self.CATEGORIES),
            (r"/v2/universe/stations/(\d+)/", self.STATIONS),
        ):
            if match := re.fullmatch(pattern, path):
                return httpx.Response(200, json=objects[int(match[1])])
        raise AssertionError(f"unserved ESI request: {request.method} {request.url}")

    def _item_page(self, request: httpx.Request, contract_id: int) -> httpx.Response:
        pages = self.item_pages[contract_id]
        page = pages[int(request.url.params["page"]) - 1]
        if callable(page):
            return page(request)
        return httpx.Response(200, json=page, headers={"X-Pages": str(len(pages))})

    def _region_page(self, request: httpx.Request, region_id: int) -> httpx.Response:
        page = self.regions[region_id]
        if callable(page):
            return page(request)
        return httpx.Response(
            200,
            json=page,
            headers={"X-Pages": "1", "Last-Modified": self.LAST_MODIFIED},
        )

    def regions_requested(self) -> list[int]:
        """The region ids whose contract pages were asked for, in order."""
        paths = [
            re.fullmatch(r"/v1/contracts/public/(\d+)/", r.url.path)
            for r in self.requests
        ]
        return [int(match[1]) for match in paths if match]

    def item_pages_requested(self, contract_id: int) -> list[int]:
        """The page numbers asked of one contract, in order, repeats included."""
        path = f"/v1/contracts/public/items/{contract_id}/"
        return [int(r.url.params["page"]) for r in self.requests if r.url.path == path]


class LookupFails(EsiServer):
    """ESI that answers the static lookups named in `failing` with an error status."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.failing: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if status := self.failing.get(request.url.path):
            self.requests.append(request)
            return httpx.Response(status)
        return super().__call__(request)

    def times_requested(self, path: str) -> int:
        return sum(request.url.path == path for request in self.requests)


class BudgetRunsLow(EsiServer):
    """ESI whose responses to `low_on` report `remain` errors left for the next 60 s."""

    low_on: str | None = None
    remain = 20

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if self.low_on and self.low_on in request.url.path:
            response.headers["X-Esi-Error-Limit-Remain"] = str(self.remain)
            response.headers["X-Esi-Error-Limit-Reset"] = "60"
        return response


class EsiCache:
    """The ESI client's Redis: plain get/set over a dict of cached entries."""

    def __init__(self):
        self.store: dict = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value


@asynccontextmanager
async def ingestion_over(server, settings: MagicMock | None = None, matcher=None):
    """Both jobs, whose real ESIClient talks to `server` and an empty cache."""
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(server)
    ) as http_client:
        client = ESIClient(MagicMock(), http_client, EsiCache())
        yield Ingestion(client, settings, matcher)


@asynccontextmanager
async def database_sessions(monkeypatch: pytest.MonkeyPatch):
    """Point the sessions both jobs open at the test database for one block."""
    engine = create_async_engine(TEST_DATABASE_URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    for module in SESSION_USERS:
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    try:
        yield
    finally:
        await engine.dispose()


@asynccontextmanager
async def whole_runs_over(server, monkeypatch, *, regions=(10000002,), matcher=None):
    """(ingestion, lock and freshness store) for whole runs that commit to the test database."""
    store: dict = {}
    async with database_sessions(monkeypatch):
        async with ingestion_over(
            server, ingestion_settings(regions), matcher
        ) as ingestion:
            with patch.object(
                job_lock.aioredis, "from_url", return_value=FakeLockRedis(store)
            ):
                yield ingestion, store


def govern(
    service: Ingestion, clock: Clock, after_errors_in: Iterable[Lane] = ()
) -> None:
    """A governor for the service, which has seen one error in each of the given lanes."""
    service.esi_client.governor = EsiGovernor(lambda: clock.now)
    for lane in after_errors_in:
        service.esi_client.governor.observe(lane, "other", 404, {})


def forget_static_data(service: Ingestion) -> None:
    """Empty the client's cache, as its 24-hour lifetime does."""
    service.esi_client.redis_client.store.clear()


class Hold:
    """A point in the run that is reached and then never left, unless released."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.released = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.reached.set()
        await self.released.wait()


def loud_records(caplog) -> list[tuple[str, str, str]]:
    """Every WARNING-or-worse record as (logger, level, complete message)."""
    return [
        (record.name, record.levelname, record.getMessage())
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


async def enrichment_state(db_session: AsyncSession, contract_id: int) -> tuple:
    """(ship flag, status, enrichment version) as stored.

    Selecting columns rather than the entity reads the database itself: an ORM object
    the session already holds would answer from its identity map.
    """
    return tuple(
        (
            await db_session.execute(
                select(
                    Contract.is_ship_contract,
                    Contract.item_processing_status,
                    Contract.enrichment_version,
                ).where(Contract.contract_id == contract_id)
            )
        ).one()
    )


async def stored_items(db_session: AsyncSession, contract_id: int) -> list[dict]:
    """Every column of every stored item row of one contract."""
    rows = await db_session.execute(
        select(ContractItem.__table__)
        .where(ContractItem.contract_id == contract_id)
        .order_by(ContractItem.record_id)
    )
    return [dict(row) for row in rows.mappings()]


async def contract_and_item_rows(db_session: AsyncSession) -> tuple[list, list]:
    """Every stored contract and item row, whole, read from the database itself."""
    contracts = await db_session.execute(
        select(Contract.__table__).order_by(Contract.contract_id)
    )
    items = await db_session.execute(
        select(ContractItem.__table__).order_by(ContractItem.record_id)
    )
    return list(contracts.all()), list(items.all())


async def visible_contracts(db_session: AsyncSession) -> set[int]:
    """The contracts the site still offers, by the predicate its queries use."""
    rows = await db_session.execute(
        select(Contract.contract_id).where(still_listed_by_esi())
    )
    return set(rows.scalars())
