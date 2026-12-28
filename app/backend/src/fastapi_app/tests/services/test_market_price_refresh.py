# ABOUTME: Tests for the hourly Jita price refresh: what it stores, when it keeps the old prices, what it logs.
# ABOUTME: Runs the real ESI client over a scripted transport, against committed rows in Postgres.
import asyncio
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event as sqla_event
from sqlalchemy import select, text, update
from structlog.testing import capture_logs

import fastapi_app.main as main_mod
import fastapi_app.services.market_price_refresh as refresh_mod
from fastapi_app.core.config import Settings, settings
from fastapi_app.core.esi_client_class import ESIClient
from fastapi_app.core.scheduler import add_market_price_refresh_job, create_scheduler
from fastapi_app.models import Contract, ContractItem, MarketTypePrice
from fastapi_app.services.market_price_refresh import MarketPriceRefreshService
from fastapi_app.services.scheduled_jobs import run_market_price_refresh_job
from fastapi_app.tests.freezing_database import FreezingDatabase

NOW = datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc)
JITA = 60003760
ORDERS_PATH = "/v1/markets/10000002/orders/"
AVERAGES_PATH = "/v1/markets/prices/"


class _NoValkey:
    """Fails on any use: a stored order page would evict user sessions."""

    def __getattr__(self, name):
        raise AssertionError(f"the price refresh used Valkey: {name}")


class _Market:
    """ESI's two market routes, answering from `pages` and `averages`."""

    def __init__(self):
        self.pages: list[list[dict]] = [[]]
        self.averages: list[dict] = [{"type_id": 1, "average_price": 100.0}]
        self.answers: dict[str, httpx.Response] = {}
        self.never_answers: str | None = None
        self.dropped_connections: dict[str, int] = {}
        self.on_request = lambda request: None
        self.requests: list[str] = []

    def sell(self, prices: dict[int, float], units: int = 4) -> None:
        """Put one order for each type on a single page."""
        self.pages = [[_order(type_id, price, units) for type_id, price in prices.items()]]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        name = "averages" if request.url.path == AVERAGES_PATH else f"page {page}"
        self.requests.append(name)
        self.on_request(request)
        if name == self.never_answers:
            await asyncio.Event().wait()
        if self.dropped_connections.get(name, 0) > 0:
            self.dropped_connections[name] -= 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if name in self.answers:
            return self.answers[name]
        if name == "averages":
            return httpx.Response(200, json=self.averages)
        assert request.url.path == ORDERS_PATH
        if int(page) > len(self.pages):
            return httpx.Response(404, json={"error": "Requested page does not exist!"})
        return httpx.Response(
            200, json=self.pages[int(page) - 1], headers={"X-Pages": str(len(self.pages))}
        )


_order_ids = iter(range(1, 10**9))


def _order(type_id: int, price: float, units: int = 4, order_id: int | None = None) -> dict:
    return {
        "order_id": order_id or next(_order_ids),
        "type_id": type_id,
        "location_id": JITA,
        "is_buy_order": False,
        "price": price,
        "volume_remain": units,
    }


class _World:
    """A refresh service, the market it reads and the table it writes."""

    def __init__(self, sessions, http_client, market):
        self.market = market
        self.now = NOW
        self.sessions = sessions
        self._http_client = http_client
        self.service = self.new_process()

    def new_process(self) -> MarketPriceRefreshService:
        client = ESIClient(settings, self._http_client, _NoValkey(), rate_limit_wait_budget=0)
        self.service = MarketPriceRefreshService(client, settings, now_fn=self._read_clock)
        return self.service

    def _read_clock(self) -> datetime:
        """Moves on with each reading, as it would during a pull that takes minutes."""
        read = self.now
        self.now += timedelta(minutes=1)
        return read

    async def refresh(self) -> dict:
        """Run the job once and return the one event it logs."""
        with capture_logs() as logs:
            await self.service.run_refresh()
        events = [log for log in logs if log.get("event_name") == "market_price_refresh"]
        assert len(events) == 1, logs
        return events[0]

    async def stored(self) -> dict[int, MarketTypePrice]:
        async with self.sessions() as session:
            rows = await session.scalars(select(MarketTypePrice))
            return {row.type_id: row for row in rows}

    async def prices(self) -> dict[int, Decimal]:
        return {type_id: row.sell_levels[0][0] for type_id, row in (await self.stored()).items()}


@pytest_asyncio.fixture
async def world(committed_sessions, monkeypatch):
    monkeypatch.setattr(refresh_mod, "AsyncSessionLocal", committed_sessions)
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    market = _Market()
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(market)
    ) as http_client:
        yield _World(committed_sessions, http_client, market)


# --- a successful pull ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pull_stores_every_type_on_sale_with_its_average(world):
    world.market.pages = [[_order(587, 10.5, 6), _order(34, 4.01, 40)], [_order(587, 9.25, 2)]]
    world.market.averages = [
        {"type_id": 587, "average_price": 10.01, "adjusted_price": 3.0},
        {"type_id": 34, "adjusted_price": 3.9},
        {"type_id": 35, "average_price": 8.0},
    ]
    event = await world.refresh()

    rows = await world.stored()
    assert set(rows) == {587, 34}
    rifter, tritanium = rows[587], rows[34]
    assert rifter.sell_levels == ((Decimal("9.25"), 2),)
    assert (rifter.sell_volume, rifter.sell_order_count) == (8, 2)
    assert rifter.average_price == Decimal("10.01")
    assert tritanium.sell_levels == ((Decimal("4.01"), 10),)
    assert tritanium.average_price is None
    assert event["success"] is True
    assert (event["pages"], event["orders"], event["types"]) == (2, 3, 2)
    assert event["duration_ms"] > 0


@pytest.mark.asyncio
async def test_every_row_carries_the_time_the_pull_started(world):
    world.market.sell({587: 10, 34: 4})
    await world.refresh()
    assert {row.priced_at for row in (await world.stored()).values()} == {NOW}


@pytest.mark.asyncio
async def test_averages_are_asked_for_before_the_order_book(world):
    world.market.pages = [[_order(587, 10)], [_order(34, 4)]]
    await world.refresh()
    assert world.market.requests == ["averages", "page 1", "page 2"]


@pytest.mark.asyncio
async def test_a_second_pull_replaces_every_price(world):
    """Production runs this path every hour, and the empty-table one only once."""
    world.market.sell({587: 10, 34: 4, 35: 8})
    await world.refresh()
    world.market.sell({587: 11, 34: 4, 36: 50})
    await world.refresh()
    assert await world.prices() == {587: 11, 34: 4, 36: 50}
    assert len({row.priced_at for row in (await world.stored()).values()}) == 1


@pytest.mark.asyncio
async def test_a_book_wider_than_one_statement_can_bind_is_stored_whole(world):
    """6,000 rows of 6 columns are 36,000 values; asyncpg binds at most 32,767."""
    for extra in (0, 7):
        prices = {type_id: type_id + extra for type_id in range(1, 6001)}
        world.market.sell(prices)
        assert (await world.refresh())["success"] is True
        assert await world.prices() == prices


@pytest.mark.asyncio
async def test_missing_averages_do_not_split_the_insert(world):
    """A third of all types have none, scattered, and each split would be a round trip."""
    inserts = []

    def note(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT"):
            inserts.append(len(parameters))

    sqla_event.listen(
        world.sessions.kw["bind"].sync_engine, "before_cursor_execute", note
    )
    world.market.sell(dict.fromkeys(range(1, 2501), 10))
    world.market.averages = [
        {"type_id": type_id, "average_price": 10} for type_id in range(1, 2501, 2)
    ]
    await world.refresh()
    assert inserts == [1000, 1000, 500]
    assert {
        type_id for type_id, row in (await world.stored()).items() if row.average_price is None
    } == set(range(2, 2501, 2))


@pytest.mark.asyncio
async def test_the_book_can_get_shorter_during_a_pull(world):
    """ESI rebuilds it every five minutes, so page 1's total may no longer hold later."""
    first, second, third = [_order(587, 10)], [_order(34, 4)], [_order(35, 8)]
    world.market.pages = [first, second, third]

    def drop_the_last_page(request):
        if request.url.params.get("page") == "2":
            world.market.pages = [first, second]

    world.market.on_request = drop_the_last_page
    assert (await world.refresh())["success"] is True
    assert world.market.requests == ["averages", "page 1", "page 2"]
    assert await world.prices() == {587: 10, 34: 4}


@pytest.mark.asyncio
async def test_the_book_can_get_longer_during_a_pull(world):
    world.market.pages = [[_order(587, 10)], [_order(34, 4)]]

    def add_a_page(request):
        if request.url.params.get("page") == "2":
            world.market.pages.append([_order(35, 8)])

    world.market.on_request = add_a_page
    await world.refresh()
    assert await world.prices() == {587: 10, 34: 4, 35: 8}


# --- a discarded pull -----------------------------------------------------------


async def _assert_discarded(world: _World, reason: str) -> None:
    before = {type_id: row.priced_at for type_id, row in (await world.stored()).items()}
    event = await world.refresh()
    assert event["log_level"] == "error"
    assert event["success"] is False
    assert reason in event["error_message"]
    after = {type_id: row.priced_at for type_id, row in (await world.stored()).items()}
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["averages", "page 1"])
async def test_a_dropped_connection_does_not_cost_the_pull(world, monkeypatch, name):
    """A pull is some 300 requests in a row, and ESI may close a connection between two."""
    monkeypatch.setattr(refresh_mod, "RECONNECT_WAIT_SECONDS", 0)
    world.market.sell({587: 10})
    world.market.dropped_connections[name] = 2
    assert (await world.refresh())["success"] is True
    assert await world.prices() == {587: 10}
    assert world.market.requests.count(name) == 3


@pytest.mark.asyncio
async def test_a_connection_that_keeps_dropping_discards_the_pull(world, monkeypatch):
    monkeypatch.setattr(refresh_mod, "RECONNECT_WAIT_SECONDS", 0)
    world.market.sell({587: 10})
    await world.refresh()
    world.market.requests.clear()
    world.market.dropped_connections["page 1"] = 99
    await _assert_discarded(world, "RemoteProtocolError")
    assert world.market.requests.count("page 1") == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, reason",
    [
        (httpx.Response(500), "500"),
        (httpx.Response(404), "404"),
        (httpx.Response(200, json=[{"order_id": 1}], headers={"X-Pages": "2"}), "KeyError"),
        (httpx.Response(200, json=[], headers={"X-Pages": "2"}), "Page 2 is empty"),
    ],
    ids=["server error", "missing page", "malformed order", "empty page"],
)
async def test_one_failed_page_keeps_the_old_prices(world, answer, reason):
    world.market.sell({587: 10, 34: 4})
    await world.refresh()
    world.market.pages = [[_order(587, 99), _order(34, 99)], [_order(35, 99)]]
    world.market.answers["page 2"] = answer
    await _assert_discarded(world, reason)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[{"type_id": 587, "adjusted_price": 10.0}]),
        httpx.Response(
            200,
            json=[{"type_id": 587, "average_price": -1}, {"type_id": 34, "average_price": 0}],
        ),
    ],
    ids=["failed", "empty", "no averages in it", "none above zero"],
)
async def test_a_pull_without_averages_keeps_the_old_prices(world, answer):
    """No Jita price can be used without an average to hold it against."""
    world.market.sell({587: 10})
    await world.refresh()
    world.market.requests.clear()
    world.market.answers["averages"] = answer
    await _assert_discarded(world, "ESI")
    assert set(world.market.requests) == {"averages"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [420, 429])
async def test_a_rate_limit_ends_the_pull_at_once(world, status):
    world.market.sell({587: 10})
    await world.refresh()
    world.market.requests.clear()
    world.market.pages = [[_order(587, 11)]] * 3
    world.market.answers["page 2"] = httpx.Response(status, headers={"Retry-After": "1"})
    await _assert_discarded(world, str(status))
    assert world.market.requests == ["averages", "page 1", "page 2"]


@pytest.mark.asyncio
async def test_a_pull_with_under_half_the_previous_types_is_discarded(world):
    world.market.sell({1: 10, 2: 10, 3: 10, 4: 10, 5: 10})
    await world.refresh()
    world.market.sell({1: 11, 2: 11})
    await _assert_discarded(world, "2 types")
    assert await world.prices() == {1: 10, 2: 10, 3: 10, 4: 10, 5: 10}


@pytest.mark.asyncio
async def test_a_pull_with_exactly_half_the_previous_types_is_kept(world):
    world.market.sell({1: 10, 2: 10, 3: 10, 4: 10})
    await world.refresh()
    world.market.sell({1: 11, 2: 11})
    await world.refresh()
    assert await world.prices() == {1: 11, 2: 11}


@pytest.mark.asyncio
async def test_a_first_pull_that_prices_nothing_is_a_failure(world):
    """An empty table must keep meaning that prices were never loaded."""
    world.market.pages = [[_order(587, 10) | {"location_id": 60008494}]]
    await _assert_discarded(world, "0 types")
    assert await world.stored() == {}


@pytest.mark.asyncio
async def test_a_pull_that_would_run_into_the_next_one_is_discarded(world, monkeypatch):
    world.market.sell({587: 10})
    await world.refresh()
    monkeypatch.setattr(settings, "MARKET_PRICE_REFRESH_INTERVAL_SECONDS", 1)
    world.market.never_answers = "page 1"
    await _assert_discarded(world, "TimeoutError")


@pytest.mark.asyncio
async def test_waiting_for_the_database_counts_towards_the_time_allowed(world, monkeypatch):
    world.market.sell({587: 10})
    await world.refresh()
    world.market.requests.clear()
    world.market.sell({587: 11})
    monkeypatch.setattr(settings, "MARKET_PRICE_REFRESH_INTERVAL_SECONDS", 2)
    async with world.sessions() as other:
        await other.execute(text("LOCK TABLE market_type_prices IN ACCESS EXCLUSIVE MODE"))
        event = await world.refresh()
    assert (event["success"], event["error_message"][:12]) == (False, "TimeoutError")
    assert world.market.requests == ["averages", "page 1"]
    assert await world.prices() == {587: 10}


@pytest.mark.asyncio
async def test_a_pull_that_reaches_its_commit_in_time_is_not_reported_as_discarded(
    world, monkeypatch
):
    world.market.sell({587: 10})
    await world.refresh()
    monkeypatch.setattr(settings, "MARKET_PRICE_REFRESH_INTERVAL_SECONDS", 4)
    sqla_event.listen(
        world.sessions.kw["bind"].sync_engine, "commit", lambda connection: time.sleep(3.2)
    )
    world.market.sell({587: 11})
    assert (await world.refresh())["success"] is True
    assert await world.prices() == {587: 11}


@pytest.mark.asyncio
@pytest.mark.parametrize("freezes", ["while replacing", "at the commit", "while measuring"])
async def test_a_database_that_stops_answering_cannot_hold_the_job(world, monkeypatch, freezes):
    """The driver waits for the server to confirm a cancelled query, for ever if need be
    (DEPLOY-9). The job would keep its only slot, and prices would age until a restart."""
    world.market.sell({587: 10})
    await world.refresh()
    monkeypatch.setattr(settings, "MARKET_PRICE_REFRESH_INTERVAL_SECONDS", 2)
    monkeypatch.setattr(refresh_mod, "COMMIT_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(refresh_mod, "COVERAGE_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr("fastapi_app.services.job_limits.UNWIND_SECONDS", 0.2)
    world.market.sell({587: 11})
    database = FreezingDatabase()
    replace, measure = refresh_mod._replace_prices, refresh_mod._measure_appraisal_coverage

    async def replace_and_freeze(*args):
        database.frozen = freezes == "while replacing"
        await replace(*args)
        database.frozen = freezes == "at the commit"

    async def freeze_and_measure(*args):
        database.frozen = True
        return await measure(*args)

    with monkeypatch.context() as patched, capture_logs() as logs:
        patched.setattr(refresh_mod, "_replace_prices", replace_and_freeze)
        patched.setattr(refresh_mod, "_measure_appraisal_coverage", freeze_and_measure)
        async with database.sessions() as sessions:
            patched.setattr(refresh_mod, "AsyncSessionLocal", sessions)
            async with asyncio.timeout(5):
                await world.service.run_refresh()  # must not raise

    outcomes = {log["event_name"]: log["success"] for log in logs if "event_name" in log}
    if freezes == "while measuring":
        assert outcomes == {"market_price_refresh": True, "market_appraisal_coverage": False}
        assert await world.prices() == {587: 11}
    else:
        assert outcomes == {"market_price_refresh": False}
        assert await world.prices() == {587: 10}

    # The database is back, and so is the job.
    world.market.sell({587: 12})
    assert (await world.refresh())["success"] is True
    assert await world.prices() == {587: 12}


@pytest.mark.asyncio
async def test_a_failure_in_the_figures_to_log_keeps_the_old_prices(world, monkeypatch):
    """A run must not report a failure over prices that it did replace."""
    world.market.sell({587: 10})
    await world.refresh()
    monkeypatch.setattr(refresh_mod, "_movement", MagicMock(side_effect=RuntimeError("simulated")))
    world.market.sell({587: 11})
    await _assert_discarded(world, "simulated")
    assert await world.prices() == {587: 10}


# --- price movement -------------------------------------------------------------


@pytest.mark.asyncio
async def test_movement_counts_types_whose_cheapest_unit_moved_over_two_percent(world):
    world.market.sell({1: 100, 2: 100, 3: 100, 4: 100, 5: 100})
    first = await world.refresh()
    assert (first["types_moved"], first["types_compared"]) == (0, 0)

    world.market.sell({1: 102, 2: 98, 3: 102.01, 4: 97.99, 6: 500})
    second = await world.refresh()
    assert (second["types_moved"], second["types_compared"]) == (2, 4)


# --- how the appraisal rules fare on live contracts -------------------------------


def _ship_contract(contract_id: int, *items: dict, **overrides) -> Contract:
    fields = {
        "contract_id": contract_id, "type": "item_exchange", "status": "unknown",
        "issuer_id": 1, "issuer_corporation_id": 1, "for_corporation": False,
        "collateral": 0, "price": 100, "start_location_region_id": 10000002,
        "date_issued": NOW - timedelta(days=1), "date_expired": NOW + timedelta(days=3650),
        "last_seen_at": NOW, "is_ship_contract": True, "item_processing_status": "COMPLETED",
    }
    rows = [
        ContractItem(
            record_id=contract_id * 10 + number,
            **{
                "quantity": 1, "is_included": True, "is_singleton": False,
                "category_id": 6, "group_id": 25, "market_group_id": 1,
            } | item,
        )
        for number, item in enumerate(items)
    ]
    return Contract(**fields | overrides, items=rows)


async def _refresh_with(world: _World, contracts: list[Contract]) -> dict:
    """Store the contracts, refresh, and return the event about the appraisal rules."""
    async with world.sessions() as session:
        session.add_all(contracts)
        await session.commit()
    deep = [_order(type_id, 100, 20) for type_id in (587, 589) for _ in range(5)]
    world.market.pages = [[*deep, _order(588, 100, 20)]]
    world.market.averages = [
        {"type_id": 587, "average_price": 100}, {"type_id": 589, "average_price": 10},
    ]
    with capture_logs() as logs:
        await world.service.run_refresh()
    assert [log["success"] for log in logs if log.get("event_name") == "market_price_refresh"] == [
        True
    ]
    events = [log for log in logs if log.get("event_name") == "market_appraisal_coverage"]
    assert len(events) == 1, logs
    return events[0]


@pytest.mark.asyncio
async def test_a_refresh_reports_what_the_rules_make_of_live_ship_contracts(world):
    hull = {"type_id": 587}
    copy = {"type_id": 691, "category_id": 9, "is_blueprint_copy": True}
    abyssal = {"type_id": 47408, "category_id": 7, "market_group_id": None}
    event = await _refresh_with(world, [
        _ship_contract(1, hull),
        _ship_contract(2, hull, type="auction", buyout=120),
        _ship_contract(3, hull, {"type_id": 44992, "is_included": False}),
        _ship_contract(4, hull, copy, copy, abyssal),
        _ship_contract(5, {"type_id": 588}),
        _ship_contract(6, {"type_id": 999}),
        _ship_contract(10, {"type_id": 589}),
        # Left out: expired, sold, and not a ship contract.
        _ship_contract(7, hull, date_expired=NOW - timedelta(days=300)),
        _ship_contract(8, hull, last_seen_at=NOW - timedelta(hours=2)),
        _ship_contract(9, hull, is_ship_contract=False),
    ])
    assert event["success"] is True
    assert (event["contracts"], event["complete"], event["comparable"]) == (7, 3, 2)
    assert event["rejected_rows"] == {
        "blueprint": 2, "not_on_market": 1, "no_jita_sell_orders": 1, "thin_market": 1,
        "price_disputed": 1,
    }


@pytest.mark.asyncio
async def test_every_live_ship_contract_is_measured_when_they_fill_several_batches(
    world, monkeypatch
):
    monkeypatch.setattr(refresh_mod, "APPRAISAL_BATCH_SIZE", 2)
    event = await _refresh_with(
        world, [_ship_contract(number, {"type_id": 587}) for number in range(1, 6)]
    )
    assert (event["contracts"], event["complete"]) == (5, 5)


@pytest.mark.asyncio
async def test_ingestion_committing_during_the_measurement_does_not_change_it(world, monkeypatch):
    """A sweep that restamps some contracts makes the others in the region look delisted."""
    monkeypatch.setattr(refresh_mod, "APPRAISAL_BATCH_SIZE", 2)
    prices_of = refresh_mod._prices_of

    async def after_a_sweep(session, type_ids):
        async with world.sessions() as ingestion:
            await ingestion.execute(
                update(Contract)
                .where(Contract.contract_id <= 2)
                .values(last_seen_at=NOW + timedelta(hours=1))
            )
            await ingestion.commit()
        return await prices_of(session, type_ids)

    monkeypatch.setattr(refresh_mod, "_prices_of", after_a_sweep)
    event = await _refresh_with(
        world, [_ship_contract(number, {"type_id": 587}) for number in range(1, 6)]
    )
    assert (event["contracts"], event["complete"]) == (5, 5)


@pytest.mark.asyncio
async def test_a_failed_measurement_does_not_fail_the_refresh(world, monkeypatch):
    def broken(**_):
        raise RuntimeError("simulated rule failure")

    monkeypatch.setattr(refresh_mod, "appraise", broken)
    event = await _refresh_with(world, [_ship_contract(1, {"type_id": 587})])
    assert event["success"] is False
    assert event["error_message"] == "RuntimeError: simulated rule failure"
    assert set(await world.prices()) == {587, 588, 589}


@pytest.mark.asyncio
async def test_a_measurement_that_hangs_is_given_up(world, monkeypatch):
    monkeypatch.setattr(refresh_mod, "COVERAGE_TIMEOUT_SECONDS", 0.5)

    async def hang(session, type_ids):
        await asyncio.Event().wait()

    monkeypatch.setattr(refresh_mod, "_prices_of", hang)
    event = await _refresh_with(world, [_ship_contract(1, {"type_id": 587})])
    assert (event["success"], event["error_message"][:12]) == (False, "TimeoutError")


@pytest.mark.asyncio
async def test_a_discarded_pull_measures_nothing(world):
    world.market.answers["averages"] = httpx.Response(500)
    with capture_logs() as logs:
        await world.service.run_refresh()
    assert not [log for log in logs if log.get("event_name") == "market_appraisal_coverage"]


# --- when it runs ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("age, pulls", [(59, False), (60, True)])
async def test_a_new_process_does_not_repeat_a_pull_under_an_hour_old(world, age, pulls):
    world.market.sell({587: 10})
    await world.refresh()
    world.market.requests.clear()
    world.now = NOW + timedelta(minutes=age)
    await world.new_process().run_refresh()
    assert bool(world.market.requests) is pulls


@pytest.mark.asyncio
async def test_only_the_first_run_of_a_process_can_be_skipped(world):
    """Runs an hour apart find prices that are a moment under an hour old."""
    world.market.sell({587: 10})
    await world.refresh()
    world.now = NOW + timedelta(minutes=59)
    await world.refresh()
    assert {row.priced_at for row in (await world.stored()).values()} == {
        NOW + timedelta(minutes=59)
    }


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/x",
        CACHE_URL="redis://localhost:6379/9",
        ESI_USER_AGENT="hangar-bay-tests",
        **overrides,
    )


def test_the_refresh_is_not_scheduled_unless_it_is_turned_on(monkeypatch):
    monkeypatch.delenv("MARKET_PRICE_REFRESH_ENABLED", raising=False)
    off = _settings()
    scheduler = create_scheduler(MagicMock(), off)
    add_market_price_refresh_job(scheduler, MagicMock(), off)
    assert scheduler.get_job("refresh_market_prices") is None


def test_the_refresh_runs_hourly_from_five_minutes_after_startup():
    on = _settings(MARKET_PRICE_REFRESH_ENABLED=True)
    scheduler = create_scheduler(MagicMock(), on)
    service = MagicMock()
    before = datetime.now().astimezone()
    add_market_price_refresh_job(scheduler, service, on)
    job = scheduler.get_job("refresh_market_prices")
    assert job.func is run_market_price_refresh_job
    assert job.args == (service,)
    assert job.trigger.interval == timedelta(hours=1)
    assert job.max_instances == 1
    first_run_in = job.next_run_time - before
    assert timedelta(minutes=5) <= first_run_in < timedelta(minutes=5, seconds=30)


@pytest.mark.asyncio
async def test_the_job_never_raises(caplog):
    service = MagicMock()
    service.run_refresh = AsyncMock(side_effect=RuntimeError("simulated job failure"))
    with caplog.at_level("INFO"):
        await run_market_price_refresh_job(service)
    service.run_refresh.assert_awaited_once()
    assert "simulated job failure" in caplog.text


@pytest.mark.asyncio
async def test_the_application_gives_the_refresh_a_client_of_its_own(monkeypatch):
    """A client keeps its connections and deadline on itself, so two jobs cannot share one."""
    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(main_mod.settings, "MARKET_PRICE_REFRESH_ENABLED", True)
    for name in ("init_cache", "close_cache", "close_http_client", "create_db_tables"):
        monkeypatch.setattr(main_mod, name, AsyncMock())
    for name in ("setup_logging", "init_http_client"):
        monkeypatch.setattr(main_mod, name, MagicMock())
    scheduler = MagicMock()
    monkeypatch.setattr(main_mod, "create_scheduler", lambda app, settings: scheduler)

    async with main_mod.lifespan(main_mod.app):
        governor = main_mod.app.state.esi_governor

    clients = {
        job.kwargs["id"]: job.kwargs["args"][0].esi_client
        for job in scheduler.add_job.call_args_list
        if hasattr(job.kwargs["args"][0], "esi_client")
    }
    prices = clients.pop("refresh_market_prices")
    assert clients
    assert all(client is not prices for client in clients.values())
    assert prices.governor is governor
    assert prices.rate_limit_wait_budget == 0
