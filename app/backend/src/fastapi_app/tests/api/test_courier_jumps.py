# ABOUTME: HTTP tests for courier distance: jumps, reward per jump, the security tier, and sorting.
# ABOUTME: Rows carry the two stored counts ingestion writes; everything served is derived from them.
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app.models.contracts import Contract

pytestmark = pytest.mark.asyncio

REGION = 99999961

# Two orders, neither derivable from the other or from the reward alone. Ascending by
# jumps: SAME_SYSTEM 0, NULL_SEC 5, SHORT 10, LONG 34. Ascending by reward per jump:
# LONG 1M, SHORT 3M, NULL_SEC 8M.
LONG, SHORT, NULL_SEC, SAME_SYSTEM, NO_REWARD, UNKNOWN, SALE = range(961001, 961008)


@pytest_asyncio.fixture
async def couriers(db_session: AsyncSession):
    now = datetime.now(timezone.utc)

    def contract(cid: int, **overrides) -> Contract:
        fields = dict(
            contract_id=cid,
            title=f"Haulage {cid}",
            price=0,
            collateral=0,
            status="unknown",
            type="courier",
            issuer_id=961,
            issuer_corporation_id=961,
            start_location_id=60003760,
            start_location_region_id=REGION,
            for_corporation=False,
            date_issued=now,
            date_expired=now + timedelta(days=7),
            last_seen_at=now,
            volume=100.0,
        )
        fields.update(overrides)
        return Contract(**fields)

    db_session.add_all(
        [
            # The high-sec route is the long way round: 34 jumps rather than 11.
            contract(LONG, reward=34_000_000.0, shortest_jumps=11, high_sec_jumps=34),
            contract(SHORT, reward=30_000_000.0, shortest_jumps=10, high_sec_jumps=10),
            contract(
                NULL_SEC, reward=40_000_000.0, shortest_jumps=5, high_sec_jumps=None
            ),
            contract(
                SAME_SYSTEM, reward=2_000_000.0, shortest_jumps=0, high_sec_jumps=0
            ),
            # ESI marks `reward` optional, so the numerator can be the missing half.
            contract(NO_REWARD, reward=None, shortest_jumps=20, high_sec_jumps=20),
            contract(UNKNOWN, reward=90_000_000.0),
            contract(SALE, type="item_exchange", price=5_000_000, reward=0.0),
        ]
    )
    await db_session.flush()


async def _rows(client: AsyncClient, query: str = "") -> list[dict]:
    response = await client.get(f"/contracts/?region_ids={REGION}{query}")
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _ids(client: AsyncClient, sort_by: str, direction: str, query: str = ""):
    rows = await _rows(client, f"&sort_by={sort_by}&sort_direction={direction}{query}")
    return [row["contract_id"] for row in rows]


@pytest.mark.parametrize(
    "contract_id, expected",
    [
        (LONG, (34, 11, "high_sec", 1_000_000.0)),
        (SHORT, (10, 10, "high_sec", 3_000_000.0)),
        # No high-sec route, so the distance is the shortest one and the tier says so.
        (NULL_SEC, (5, 5, "crosses_low_sec", 8_000_000.0)),
        # Zero jumps is a distance, but there is nothing to divide the reward by.
        (SAME_SYSTEM, (0, 0, "high_sec", None)),
        (NO_REWARD, (20, 20, "high_sec", None)),
        (UNKNOWN, (None, None, None, None)),
        (SALE, (None, None, None, None)),
    ],
)
async def test_a_row_serves_its_distance_tier_and_reward_per_jump(
    client: AsyncClient, couriers, contract_id: int, expected: tuple
):
    fields = ("jumps", "shortest_jumps", "route_security_tier", "reward_per_jump")

    row = {row["contract_id"]: row for row in await _rows(client)}[contract_id]
    detail = (await client.get(f"/contracts/{contract_id}")).json()

    assert tuple(row[field] for field in fields) == expected
    assert tuple(detail[field] for field in fields) == expected


# A search joins the item table and is paginated by a different query, so each order is
# asserted on both paths. Full id lists, because "the unknown rows are last" would also
# hold with the known ones out of order.
@pytest.mark.parametrize("query", ["", "&search=Haulage"], ids=["simple", "joined"])
async def test_jumps_sorts_both_ways_with_unknown_distances_last(
    client: AsyncClient, couriers, query: str
):
    unknown = [UNKNOWN, SALE]
    assert await _ids(client, "jumps", "asc", query) == [
        SAME_SYSTEM,
        NULL_SEC,
        SHORT,
        NO_REWARD,
        LONG,
        *unknown,
    ]
    assert await _ids(client, "jumps", "desc", query) == [
        LONG,
        NO_REWARD,
        SHORT,
        NULL_SEC,
        SAME_SYSTEM,
        *unknown,
    ]


@pytest.mark.parametrize("query", ["", "&search=Haulage"], ids=["simple", "joined"])
async def test_reward_per_jump_sorts_both_ways_with_undefined_rates_last(
    client: AsyncClient, couriers, query: str
):
    """UNKNOWN has the largest reward and SAME_SYSTEM the shortest trip. Neither may read as
    the best value on the board."""
    without_a_rate = [SAME_SYSTEM, NO_REWARD, UNKNOWN, SALE]
    assert await _ids(client, "reward_per_jump", "asc", query) == [
        LONG,
        SHORT,
        NULL_SEC,
        *without_a_rate,
    ]
    assert await _ids(client, "reward_per_jump", "desc", query) == [
        NULL_SEC,
        SHORT,
        LONG,
        *without_a_rate,
    ]
