# ABOUTME: Tests for the hourly read of the Jita order book: what it stores, discards and logs.
# ABOUTME: A scripted ESI answers real requests, and rows are committed to a real database.
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from structlog.testing import capture_logs

import fastapi_app.main as main
import fastapi_app.services.market_price_refresh as refresh
from fastapi_app.core.config import Settings, settings
from fastapi_app.core.deadline import Deadline
from fastapi_app.core.esi_client_class import ESIClient
from fastapi_app.core.esi_governor import EsiGovernor
from fastapi_app.core.scheduler import add_market_price_refresh_job, create_scheduler
from fastapi_app.models import Contract, ContractItem, MarketTypePrice
from fastapi_app.services.enrichment_version import ENRICHMENT_VERSION
from fastapi_app.services.market_price_refresh import MarketPriceRefreshService
from fastapi_app.services.scheduled_jobs import run_market_price_refresh_job
from fastapi_app.tests.clock_double import Clock

JITA = 60003760
HULL, MODULE, RIG, BLUEPRINT = 587, 2048, 31790, 691


class MarketWorld:
    """The refresh service against a scripted ESI, a movable clock and a real database."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.now = datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc)
        self.pages: list[list[dict]] = [[]]
        self.averages: list[dict] = []
        self.answers: dict[str, httpx.Response] = {}
        self.requested: list[str] = []
        self.before_answer = lambda name: None
        self._order_id = 0
        self.service = self.new_service()

    def new_service(self) -> MarketPriceRefreshService:
        """What the scheduler holds after a restart."""
        return MarketPriceRefreshService(
            settings,
            EsiGovernor(),
            http_client=httpx.AsyncClient(
                base_url="https://esi.evetech.net", transport=httpx.MockTransport(self._esi)
            ),
        )

    def _esi(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/markets/prices/":
            name, page = "averages", 0
        else:
            assert request.url.path == "/v1/markets/10000002/orders/"
            page = int(request.url.params["page"])
            name = f"page {page}"
        self.requested.append(name)
        self.before_answer(name)
        if name in self.answers:
            return self.answers[name]
        if name == "averages":
            return httpx.Response(200, content=json.dumps(self.averages))
        if page > len(self.pages):
            return httpx.Response(404, json={"error": "Requested page does not exist!"})
        return httpx.Response(
            200, content=json.dumps(self.pages[page - 1]),
            headers={"X-Pages": str(len(self.pages))},
        )

    def order(self, type_id: int, price: float, units: int = 100) -> dict:
        self._order_id += 1
        return {
            "order_id": self._order_id, "type_id": type_id, "location_id": JITA,
            "is_buy_order": False, "price": price, "volume_remain": units,
        }

    def sell(self, prices: dict[int, float], *, orders_each: int = 5) -> None:
        """Put these types on sale, one page each, and make their price ESI's average."""
        self.pages = [
            [self.order(type_id, price) for _ in range(orders_each)]
            for type_id, price in prices.items()
        ]
        self.averages = [
            {"type_id": type_id, "average_price": price} for type_id, price in prices.items()
        ]

    async def run(self) -> dict:
        """Run the refresh and return its own log event, or {} if it logged none."""
        with capture_logs() as logs:
            await self.service.run_refresh()
        self.logs = logs
        return next((e for e in logs if e.get("event_name") == "market_price_refresh"), {})

    def coverage(self) -> dict:
        """The appraisal counts the last run logged."""
        return next(e for e in self.logs if e.get("event_name") == "market_appraisal_coverage")

    async def stored(self) -> dict[int, MarketTypePrice]:
        async with self.sessions() as db:
            rows = (await db.execute(select(MarketTypePrice))).scalars()
            return {row.type_id: row for row in rows}

    async def unit_prices(self) -> dict[int, str]:
        return {type_id: row.sell_levels[0][0] for type_id, row in (await self.stored()).items()}

    async def add_contract(self, contract_id: int, *items: ContractItem, **changes) -> None:
        values = {
            "contract_id": contract_id, "issuer_id": 1, "issuer_corporation_id": 1,
            "start_location_id": JITA, "start_location_region_id": 10000002,
            "type": "item_exchange", "status": "unknown", "for_corporation": False,
            "price": 90, "collateral": 0, "date_issued": self.now - timedelta(days=1),
            "date_expired": datetime.now(timezone.utc) + timedelta(days=400),
            "item_processing_status": "COMPLETED", "enrichment_version": ENRICHMENT_VERSION,
            "is_ship_contract": True, "last_seen_at": self.now,
        } | changes
        async with self.sessions() as db, db.begin():
            db.add(Contract(**values, items=list(items)))


def _item(type_id: int, category_id: int, group_id: int, **changes) -> ContractItem:
    values = {
        "type_id": type_id, "quantity": 1, "is_included": True, "is_singleton": False,
        "category_id": category_id, "group_id": group_id, "market_group_id": 1,
    } | changes
    return ContractItem(**values)


def hull(**changes) -> ContractItem:
    return _item(HULL, 6, 25, **changes)


@pytest_asyncio.fixture
async def world(committed_sessions, monkeypatch):
    monkeypatch.setattr(refresh, "AsyncSessionLocal", committed_sessions)
    market = MarketWorld(committed_sessions)
    monkeypatch.setattr(refresh, "_utc_now", lambda: market.now)
    return market


# ---------- what a refresh stores ----------

@pytest.mark.asyncio
async def test_every_page_is_read_and_each_type_stored_with_its_average(world):
    world.pages = [
        [world.order(HULL, 100.25, 3), world.order(HULL, 110, 5)],
        [world.order(MODULE, 7, 400), world.order(HULL, 90, 8)],
        [world.order(MODULE, 7, 400)],
    ]
    world.averages = [{"type_id": HULL, "average_price": 99.9}]

    event = await world.run()

    assert world.requested == ["averages", "page 1", "page 2", "page 3"]
    rows = await world.stored()
    assert set(rows) == {HULL, MODULE}
    assert rows[HULL].sell_levels == [["90", 4]]
    assert rows[HULL].sell_volume == 16
    assert rows[HULL].sell_order_count == 3
    assert rows[HULL].average_price == Decimal("99.9")
    assert rows[MODULE].sell_levels == [["7", 200]]
    assert rows[MODULE].average_price is None
    assert event["success"] is True
    assert event["log_level"] == "info"
    assert event["pages"] == 3
    assert event["orders_kept"] == 5
    assert event["types_priced"] == 2
    assert event["duration_ms"] >= 0


@pytest.mark.asyncio
async def test_every_row_carries_the_time_the_read_started(world):
    """The age shown to a reader must never be less than the time since ESI was asked."""
    world.sell({HULL: 100, MODULE: 7})
    started = world.now

    def time_passes(name):
        world.now += timedelta(minutes=3)

    world.before_answer = time_passes
    await world.run()
    assert {row.priced_at for row in (await world.stored()).values()} == {started}


@pytest.mark.asyncio
async def test_a_later_refresh_replaces_every_row_and_drops_types_no_longer_sold(world):
    world.sell({HULL: 100, MODULE: 7, RIG: 50})
    await world.run()
    world.now += timedelta(hours=1)
    world.sell({HULL: 105, MODULE: 7})
    event = await world.run()
    assert event["success"] is True
    assert await world.unit_prices() == {HULL: "105", MODULE: "7"}
    assert {row.priced_at for row in (await world.stored()).values()} == {world.now}


@pytest.mark.asyncio
async def test_a_refresh_of_more_types_than_one_statement_can_carry(world):
    """asyncpg allows 32,767 parameters in a statement; six columns of 6,000 types exceed it
    if they are ever sent as one VALUES list (TEST-11)."""
    types = range(1, 6001)
    world.pages = [[world.order(type_id, 10) for type_id in types]]
    world.averages = [{"type_id": 1, "average_price": 10}]
    event = await world.run()
    assert event["types_priced"] == 6000
    assert len(await world.stored()) == 6000


@pytest.mark.asyncio
async def test_the_list_may_grow_or_shrink_while_it_is_read(world):
    """ESI rebuilds it every five minutes, and a read takes longer than that."""
    world.sell({HULL: 100, MODULE: 7})

    def grow(name):
        if name == "page 2" and len(world.pages) == 2:
            world.pages.append([world.order(RIG, 50)])

    world.before_answer = grow
    await world.run()
    assert set(await world.stored()) == {HULL, MODULE, RIG}

    world.now += timedelta(hours=1)
    world.sell({HULL: 100, MODULE: 7, RIG: 50})

    def shrink(name):
        if name == "page 3":
            world.pages.pop()

    world.before_answer = shrink
    event = await world.run()
    assert event["success"] is True
    assert event["pages"] == 2
    assert set(await world.stored()) == {HULL, MODULE}


# ---------- when a read is discarded ----------

def _failing(name: str, status: int):
    def arrange(world):
        world.answers[name] = httpx.Response(status, json={"error": "simulated"})

    return arrange


def _no_averages(world):
    world.averages = []


def _nothing_at_jita(world):
    for page in world.pages:
        for order in page:
            order["location_id"] = 60008494


def _too_few_types(world):
    world.sell({HULL: 100})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(_failing("averages", 500), id="averages-fail"),
        pytest.param(_failing("page 1", 404), id="first-page-missing"),
        pytest.param(_failing("page 2", 503), id="a-later-page-fails"),
        pytest.param(_failing("page 2", 404), id="a-page-short-of-the-last-is-missing"),
        pytest.param(_failing("page 2", 429), id="rate-limited"),
        pytest.param(_failing("page 2", 420), id="error-limited"),
        pytest.param(_no_averages, id="no-averages"),
        pytest.param(_nothing_at_jita, id="no-type-priced"),
        pytest.param(_too_few_types, id="under-half-the-types"),
    ],
)
async def test_a_discarded_read_leaves_the_last_good_prices(world, arrange, monkeypatch):
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    world.sell({HULL: 100, MODULE: 7, RIG: 50})
    await world.run()
    first_read_at = world.now
    world.now += timedelta(hours=1)
    world.sell({HULL: 200, MODULE: 14, RIG: 100})
    arrange(world)

    event = await world.run()

    assert event["success"] is False
    assert event["log_level"] == "error"
    assert event["error_message"]
    assert await world.unit_prices() == {HULL: "100", MODULE: "7", RIG: "50"}
    assert {row.priced_at for row in (await world.stored()).values()} == {first_read_at}


@pytest.mark.asyncio
async def test_exactly_half_the_previous_types_is_enough(world):
    world.sell({HULL: 100, MODULE: 7})
    await world.run()
    world.now += timedelta(hours=1)
    world.sell({HULL: 100})
    assert (await world.run())["success"] is True
    assert set(await world.stored()) == {HULL}


@pytest.mark.asyncio
async def test_a_first_read_that_prices_nothing_stores_nothing(world):
    world.averages = [{"type_id": HULL, "average_price": 100}]
    event = await world.run()
    assert event["success"] is False
    assert await world.stored() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [420, 429])
async def test_a_rate_limit_ends_the_read_at_once(world, status, monkeypatch):
    """Contract ingestion needs what is left of ESI's patience more than prices do."""
    sleep = AsyncMock()
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", sleep)
    world.sell({HULL: 100, MODULE: 7, RIG: 50})
    world.answers["page 2"] = httpx.Response(status, headers={"Retry-After": "1"})
    await world.run()
    assert world.requested == ["averages", "page 1", "page 2"]
    sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["averages", "page 2"])
@pytest.mark.parametrize(
    "error", [httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectTimeout]
)
async def test_a_dropped_connection_does_not_cost_the_whole_read(world, monkeypatch, name, error):
    monkeypatch.setattr(refresh.asyncio, "sleep", AsyncMock())
    world.sell({HULL: 100, MODULE: 7})
    failures = iter([error("dropped"), error("dropped")])

    def drop(requested):
        if requested == name and (failure := next(failures, None)):
            raise failure

    world.before_answer = drop
    assert (await world.run())["success"] is True
    assert set(await world.stored()) == {HULL, MODULE}
    assert world.requested.count(name) == 3


@pytest.mark.asyncio
async def test_a_connection_dropped_three_times_discards_the_read(world, monkeypatch):
    monkeypatch.setattr(refresh.asyncio, "sleep", AsyncMock())
    world.sell({HULL: 100, MODULE: 7})

    def drop(requested):
        if requested == "page 2":
            raise httpx.RemoteProtocolError("dropped")

    world.before_answer = drop
    event = await world.run()
    assert event["success"] is False
    assert event["error_message"] == "RemoteProtocolError: dropped"
    assert world.requested == ["averages", "page 1", "page 2", "page 2", "page 2"]
    assert await world.stored() == {}


@pytest.mark.asyncio
async def test_a_read_stops_in_time_for_the_next_one(world, monkeypatch):
    clock = Clock(monkeypatch)
    world.sell({HULL: 100, MODULE: 7, RIG: 50})
    world.before_answer = lambda name: clock.advance(1000)
    event = await world.run()
    assert event["success"] is False
    assert world.requested == ["averages", "page 1", "page 2"]
    assert await world.stored() == {}


# ---------- when a refresh is skipped ----------

@pytest.mark.asyncio
async def test_a_restart_does_not_repeat_a_read_under_an_hour_old(world):
    world.sell({HULL: 100})
    await world.run()
    world.requested.clear()
    world.now += timedelta(minutes=59)
    world.service = world.new_service()
    assert await world.run() == {}
    assert world.requested == []

    world.now += timedelta(minutes=1)
    world.service = world.new_service()
    assert (await world.run())["success"] is True


@pytest.mark.asyncio
async def test_a_scheduled_run_a_moment_early_is_not_skipped(world):
    """Two runs an hour apart can start a little less than an hour apart. Skipping the
    second would leave prices two hours old."""
    world.sell({HULL: 100})
    await world.run()
    world.now += timedelta(minutes=59, seconds=59)
    assert (await world.run())["success"] is True


# ---------- what a refresh reports ----------

@pytest.mark.asyncio
async def test_price_movement_counts_only_types_priced_both_times(world):
    """Moves of exactly 2% do not count."""
    world.sell({1: 100, 2: 100, 3: 100, 4: 100, 5: 100})
    first = await world.run()
    assert (first["types_priced_before"], first["types_moved"]) == (0, 0)
    world.now += timedelta(hours=1)
    world.sell({1: 100, 2: 102, 3: 102.01, 4: 97.99, 6: 500})
    second = await world.run()
    assert second["types_priced_before"] == 5
    assert second["types_priced_both_times"] == 4
    assert second["types_moved"] == 2


@pytest.mark.asyncio
async def test_appraisal_coverage_of_live_ship_contracts_is_logged(world):
    world.sell({HULL: 100, MODULE: 7})
    blueprint = _item(BLUEPRINT, 9, 105, is_blueprint_copy=True)
    await world.add_contract(1, hull())
    await world.add_contract(2, hull(), _item(MODULE, 7, 62, is_included=False))
    await world.add_contract(3, hull(), blueprint, _item(RIG, 7, 773))
    await world.add_contract(4, _item(999, 6, 25), _item(999, 6, 25))
    await world.add_contract(5, hull(), type="auction", buyout=80)
    # None of these is a live ship contract.
    await world.add_contract(6, hull(), date_expired=world.now - timedelta(days=30))
    await world.add_contract(7, hull(), last_seen_at=world.now - timedelta(hours=1))
    await world.add_contract(8, _item(MODULE, 7, 62), is_ship_contract=False)

    await world.run()

    coverage = world.coverage()
    assert coverage["success"] is True
    assert coverage["live_ship_contracts"] == 5
    assert coverage["complete"] == 3
    assert coverage["comparable"] == 2
    # The rig is counted too, though it is left out of its ship's value.
    assert coverage["rejected_rows"] == {"blueprint": 1, "no_jita_sell_orders": 3}


@pytest.mark.asyncio
async def test_a_failure_to_measure_coverage_keeps_the_new_prices(world, monkeypatch):
    monkeypatch.setattr(refresh, "appraise", MagicMock(side_effect=RuntimeError("simulated")))
    world.sell({HULL: 100})
    await world.add_contract(1, hull())
    event = await world.run()
    assert event["success"] is True
    assert await world.unit_prices() == {HULL: "100"}
    assert [(log["log_level"], log["event"], log.get("exc_info")) for log in world.logs[1:]] == [
        ("warning", "Failed to measure how many contracts the new prices can appraise.", True)
    ]


# ---------- the scheduled job ----------

def test_the_refresh_is_off_unless_switched_on():
    assert Settings.model_fields["MARKET_PRICE_REFRESH_ENABLED"].default is False
    scheduler = create_scheduler(MagicMock(), settings)
    add_market_price_refresh_job(scheduler, MagicMock(), settings)
    assert scheduler.get_jobs() == []


def test_the_job_runs_hourly_one_at_a_time_starting_five_minutes_after_boot(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_PRICE_REFRESH_ENABLED", True)
    scheduler = create_scheduler(MagicMock(), settings)
    service = MagicMock()
    before = datetime.now(timezone.utc)
    add_market_price_refresh_job(scheduler, service, settings)
    job = scheduler.get_job("refresh_market_prices")
    assert job.func is run_market_price_refresh_job
    assert job.args == (service,)
    assert job.trigger.interval == timedelta(hours=1)
    assert job.max_instances == 1
    assert timedelta(seconds=299) < job.next_run_time - before < timedelta(seconds=330)


@pytest.mark.asyncio
async def test_the_job_never_raises(caplog):
    service = MagicMock()
    service.run_refresh = AsyncMock(side_effect=RuntimeError("simulated job failure"))
    with caplog.at_level(logging.INFO):
        await run_market_price_refresh_job(service)
    service.run_refresh.assert_awaited_once()
    assert "simulated job failure" in caplog.text


@pytest.mark.asyncio
async def test_startup_registers_the_refresh_with_the_shared_governor(monkeypatch):
    """ESI's limits apply to our address, so every client must share what is known of them."""
    monkeypatch.setattr(main.settings, "ENVIRONMENT", "test")
    registered = []
    for name in ("init_cache", "close_cache", "close_http_client", "create_db_tables"):
        monkeypatch.setattr(main, name, AsyncMock())
    for name in (
        "setup_logging", "init_http_client", "create_scheduler", "add_aggregation_job",
        "add_watchlist_matcher_job", "add_discord_delivery_job",
    ):
        monkeypatch.setattr(main, name, MagicMock())
    monkeypatch.setattr(
        main, "add_market_price_refresh_job",
        lambda scheduler, service, _: registered.append(service),
    )
    # The application outlives this test, so what startup leaves on it must be taken back.
    monkeypatch.setattr(main.app.state, "esi_governor", None, raising=False)
    async with main.lifespan(main.app):
        [service] = registered
        assert service.esi_client.governor is main.app.state.esi_governor
        assert isinstance(service.esi_client, ESIClient)


def test_the_time_limit_leaves_room_before_the_next_read(monkeypatch):
    limits = []
    monkeypatch.setattr(Deadline, "after", classmethod(lambda cls, s: limits.append(s)))
    service = MarketPriceRefreshService(settings, EsiGovernor())
    service._start_deadline()
    assert limits == [2700]
