# ABOUTME: Pins the request-scoped ESIClient wiring in core/dependencies.py.
# ABOUTME: Deleting either of its keyword arguments would keep the rest of the suite green.
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request

import fastapi_app.main as main_module
from fastapi_app.core.dependencies import get_esi_client
from fastapi_app.core.esi_governor import EsiGovernor
from fastapi_app.tests.clock_double import Clock

pytestmark = pytest.mark.asyncio


def _request(**app_state) -> Request:
    """A request to an application whose state holds only what is given."""
    app = FastAPI()
    for name, value in app_state.items():
        setattr(app.state, name, value)
    return Request({"type": "http", "app": app})


async def test_get_esi_client_sets_a_1s_rate_limit_wait_budget():
    """The request-scoped client must fail fast rather than hold a user's connection
    through ESI's cool-down (design: watchlist add pipeline). No behavioral test of
    the watchlist API would fail if this wiring were dropped — a 60s default budget
    still lets those tests' short mocked backoffs complete — so this pins the
    constructor argument directly.
    """
    client = await get_esi_client(
        request=_request(),
        settings=MagicMock(),
        http_client=MagicMock(),
        redis_client=MagicMock(),
    )

    assert client.rate_limit_wait_budget == 1.0


async def test_get_esi_client_is_labelled_as_a_request_caller():
    """The request counter separates user traffic from ingestion by this label alone;
    without it a watchlist add is counted as ingestion's own request."""
    client = await get_esi_client(
        request=_request(),
        settings=MagicMock(),
        http_client=MagicMock(),
        redis_client=MagicMock(),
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
                request=_request(),
                settings=MagicMock(),
                http_client=MagicMock(),
                redis_client=MagicMock(),
            )
        )
        clock.advance(4)

    assert [client.deadline.remaining() for client in clients] == [2, 6]


async def test_lifespan_and_request_clients_share_one_governor(monkeypatch):
    """Two governors would each see half of the errors ESI charges to our one address."""

    async def initialize(*args, **kwargs):
        return None

    services = []
    for name in ("create_db_tables", "init_cache", "close_cache", "close_http_client"):
        monkeypatch.setattr(main_module, name, initialize)
    for name in ("setup_logging", "validate_sso_configuration", "init_http_client"):
        monkeypatch.setattr(main_module, name, MagicMock())
    monkeypatch.setattr(main_module, "create_scheduler", MagicMock())
    monkeypatch.setattr(main_module, "add_watchlist_matcher_job", MagicMock())
    for name in ("add_discovery_job", "add_enrichment_job"):
        monkeypatch.setattr(
            main_module,
            name,
            lambda scheduler, service, settings: services.append(service),
        )
    # The application outlives this test, so what startup leaves on it must be taken back.
    monkeypatch.setattr(main_module.app.state, "esi_governor", None, raising=False)

    async with main_module.app.router.lifespan_context(main_module.app):
        client = await get_esi_client(
            request=Request({"type": "http", "app": main_module.app}),
            settings=MagicMock(),
            http_client=MagicMock(),
            redis_client=MagicMock(),
        )

    assert len(services) == 2
    assert isinstance(client.governor, EsiGovernor)
    assert all(client.governor is service.esi_client.governor for service in services)


async def test_a_request_is_served_without_a_governor_when_startup_has_not_run():
    """The API tests never run the lifespan (pitfall TEST-10), and must not need to."""
    client = await get_esi_client(
        request=_request(),
        settings=MagicMock(),
        http_client=MagicMock(),
        redis_client=MagicMock(),
    )

    assert client.governor is None
