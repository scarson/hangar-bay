# ABOUTME: Pins the request-scoped ESIClient wiring in core/dependencies.py.
# ABOUTME: Deleting either of its keyword arguments would keep the rest of the suite green.
from unittest.mock import MagicMock

import pytest

from fastapi_app.core.dependencies import get_esi_client
from fastapi_app.tests.clock_double import Clock

pytestmark = pytest.mark.asyncio


async def test_get_esi_client_sets_a_1s_rate_limit_wait_budget():
    """The request-scoped client must fail fast rather than hold a user's connection
    through ESI's cool-down (design: watchlist add pipeline). No behavioral test of
    the watchlist API would fail if this wiring were dropped — a 60s default budget
    still lets those tests' short mocked backoffs complete — so this pins the
    constructor argument directly.
    """
    client = await get_esi_client(
        settings=MagicMock(), http_client=MagicMock(), redis_client=MagicMock()
    )

    assert client.rate_limit_wait_budget == 1.0


async def test_get_esi_client_is_labelled_as_a_request_caller():
    """The request counter separates user traffic from ingestion by this label alone;
    without it a watchlist add is counted as ingestion's own request."""
    client = await get_esi_client(
        settings=MagicMock(), http_client=MagicMock(), redis_client=MagicMock()
    )

    assert client.caller == "request"


async def test_each_request_starts_with_ten_seconds_for_all_of_its_esi_calls(
    monkeypatch,
):
    """The allowance belongs to one request: a later one must not inherit what is left."""
    clock = Clock(monkeypatch)
    clients = []
    for _ in range(2):
        clients.append(
            await get_esi_client(
                settings=MagicMock(), http_client=MagicMock(), redis_client=MagicMock()
            )
        )
        clock.advance(4)

    assert [client.deadline.remaining() for client in clients] == [2, 6]
