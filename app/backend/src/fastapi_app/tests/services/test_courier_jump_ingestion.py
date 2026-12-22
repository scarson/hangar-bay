# ABOUTME: Tests that ingestion stores courier jump counts, through the real writer and upsert.
# ABOUTME: Uses a small hand-built solar-system map; the search itself is tested in test_route_graph.py.
import logging
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import fastapi_app.services.background_aggregation as bg_agg
from fastapi_app.models.contracts import Contract
from fastapi_app.services.route_graph import SolarSystemMap
from fastapi_app.tests.services.test_background_aggregation import (
    _make_service,
    _ship_contract_dict,
)

pytestmark = pytest.mark.asyncio

# Station -> the system it is in. HOME and HUB have a two-jump route through low-sec and a
# three-jump route that stays in high-sec; FRONTIER is only reachable through low-sec, and
# ISLAND not at all.
HOME_STATION, HUB_STATION, FRONTIER_STATION, ISLAND_STATION = (
    60000001,
    60000002,
    60000003,
    60000004,
)
PLAYER_STRUCTURE = 1_040_000_000_000
STATION_SYSTEMS = {
    HOME_STATION: 1,
    HUB_STATION: 2,
    FRONTIER_STATION: 3,
    ISLAND_STATION: 4,
}


def _hand_built_map() -> SolarSystemMap:
    security = {1: 0.9, 2: 0.9, 3: 0.2, 4: 0.9, 10: 0.3, 11: 0.8, 12: 0.8}
    neighbours = {
        1: {10, 11},
        10: {1, 2},
        11: {1, 12},
        12: {11, 2},
        2: {10, 12, 3},
        3: {2},
        4: set(),
    }
    return SolarSystemMap(security, neighbours)


@pytest.fixture(autouse=True)
def solar_systems(monkeypatch):
    loaded = _hand_built_map()
    monkeypatch.setattr(bg_agg, "solar_system_map", lambda: loaded)


def _service():
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=lambda station: {"system_id": STATION_SYSTEMS[station]}
    )
    return service


def _courier(cid: int, start: int, end: int, **overrides) -> dict:
    return {
        **_ship_contract_dict(cid),
        "type": "courier",
        "price": 0.0,
        "reward": 6_000_000.0,
        "start_location_id": start,
        "end_location_id": end,
        **overrides,
    }


async def _stored_counts(db_session: AsyncSession) -> dict[int, tuple]:
    rows = await db_session.execute(
        select(Contract.contract_id, Contract.shortest_jumps, Contract.high_sec_jumps)
    )
    return {cid: (shortest, high_sec) for cid, shortest, high_sec in rows}


async def test_each_kind_of_route_stores_its_two_counts(db_session: AsyncSession):
    await _service()._process_contracts(
        db_session,
        [
            _courier(1, HOME_STATION, HUB_STATION),
            # A real job with a real distance: no high-sec route is not "unknown".
            _courier(2, HUB_STATION, FRONTIER_STATION),
            _courier(3, HOME_STATION, HOME_STATION),
            _courier(4, HOME_STATION, ISLAND_STATION),
            _courier(5, HOME_STATION, PLAYER_STRUCTURE),
            # Two unresolved ends are not the same place, so this is unknown rather than 0.
            _courier(6, PLAYER_STRUCTURE, PLAYER_STRUCTURE),
        ],
    )

    assert await _stored_counts(db_session) == {
        1: (2, 3),
        2: (1, None),
        3: (0, 0),
        4: (None, None),
        5: (None, None),
        6: (None, None),
    }


async def test_only_couriers_get_counts_whatever_leads_the_batch(
    db_session: AsyncSession,
):
    """bulk_upsert takes its column set from the first row. A leading row without these keys
    would drop them for every courier behind it."""
    sale = _courier(11, HOME_STATION, HUB_STATION, type="item_exchange")

    await _service()._process_contracts(
        db_session, [sale, _courier(12, HOME_STATION, HUB_STATION)]
    )

    assert await _stored_counts(db_session) == {11: (None, None), 12: (2, 3)}


async def test_a_courier_stored_before_the_map_existed_gains_counts_when_next_seen(
    db_session: AsyncSession, monkeypatch
):
    """How rows already in the database are filled: every run re-upserts every listed
    contract, so the first run with a map is enough."""
    service = _service()
    with monkeypatch.context() as without_a_map:
        without_a_map.setattr(
            bg_agg, "solar_system_map", lambda: SolarSystemMap({}, {})
        )
        await service._process_contracts(
            db_session, [_courier(21, HOME_STATION, HUB_STATION)]
        )
    assert await _stored_counts(db_session) == {21: (None, None)}

    await service._process_contracts(
        db_session, [_courier(21, HOME_STATION, HUB_STATION)]
    )
    assert await _stored_counts(db_session) == {21: (2, 3)}


@pytest.mark.parametrize(
    "new_end, expected",
    [(FRONTIER_STATION, (3, None)), (ISLAND_STATION, (None, None))],
)
async def test_a_re_sighted_courier_never_keeps_a_count_for_another_route(
    db_session: AsyncSession, new_end: int, expected: tuple
):
    """Both columns move together, to NULL included: a stale count would describe a route
    the contract does not have."""
    service = _service()
    await service._process_contracts(
        db_session, [_courier(31, HOME_STATION, HUB_STATION)]
    )
    assert await _stored_counts(db_session) == {31: (2, 3)}

    await service._process_contracts(db_session, [_courier(31, HOME_STATION, new_end)])

    assert await _stored_counts(db_session) == {31: expected}


async def test_ingestion_without_the_map_file_stores_unknown_and_says_so_once(
    db_session: AsyncSession, monkeypatch, tmp_path, caplog
):
    """The state of every checkout until the full crawl is run."""
    from fastapi_app.services import route_graph

    monkeypatch.setattr(
        route_graph, "SOLAR_SYSTEMS_FILE", tmp_path / "solar_systems.tsv"
    )
    monkeypatch.setattr(bg_agg, "solar_system_map", route_graph.solar_system_map)
    route_graph.solar_system_map.cache_clear()
    try:
        with caplog.at_level(logging.WARNING):
            persisted = await _service()._process_contracts(
                db_session,
                [
                    _courier(41, HOME_STATION, HUB_STATION),
                    _courier(42, HOME_STATION, HOME_STATION),
                ],
            )
    finally:
        route_graph.solar_system_map.cache_clear()

    assert persisted == 2
    assert await _stored_counts(db_session) == {41: (None, None), 42: (None, None)}
    assert (
        len([r for r in caplog.records if "jump counts are unknown" in r.message]) == 1
    )
