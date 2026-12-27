"""Tests for ESIClient's fetch paths: single-object endpoints and the paginated ETag helper.

Found live during the design phase: the paginated ETag helper accumulates with
`full_data.extend(page_data)`, which flattens a dict payload into its KEYS —
so /universe/types/{id} came back as a list of field-name strings and killed
the aggregation run. Unit tests with dict-returning mocks could never catch it
(the mock bypassed the seam); these tests pin the client's actual return shape
against a mocked HTTP layer instead.

The second half of this file characterizes `get_esi_data_with_etag_caching` —
conditional requests, the 304 cache-serve, TTL derivation, pagination
termination, and error propagation — pinning observed behavior so the loop can
be decomposed without drift.

The next section covers contract item pages, which are read without the cache and
must be complete: real `httpx` responses over a controlled transport, because the
item reader decides completeness from the status, headers and body of each one.

The request-counting section uses the same controlled transport and reads the counter
back from the Prometheus registry. The region-sweep section scripts the exact pages ESI
serves, in order, because what matters there is which generation each one came from.
The deadline section moves a clock by hand, so its waits and time limits cost nothing.
The error-budget section does the same for a client that shares a rate-limit governor.
The market section answers with literal JSON text, because a price must reach the caller
as the digits ESI sent.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from fastapi_app.core.config import Settings
from fastapi_app.core.deadline import Deadline
from fastapi_app.core.esi_client_class import (
    RATE_LIMIT_SLEEP_CEILING,
    ESIClient,
    _rate_limit_wait,
    esi_outcome_label,
    esi_route_label,
)
from fastapi_app.core.esi_governor import EsiGovernor, Lane
from fastapi_app.core.exceptions import (
    ESIBudgetExhaustedError,
    ESIDeadlineExceededError,
    ESIRequestFailedError,
    ESISweepInconsistentError,
)
from fastapi_app.tests.clock_double import Clock, StandingStill
from fastapi_app.tests.metric_samples import label_values, metric_value

pytestmark = pytest.mark.asyncio

TYPE_PAYLOAD = {"type_id": 587, "name": "Tristan", "group_id": 25, "market_group_id": 1367}

ETAG_PATH = "/v1/test/"
ETAG_KEY_PAGE_1 = "etag:/v1/test/?page=1"
DATA_KEY_PAGE_1 = "data:/v1/test/?page=1"

ESI_LOGGER = "fastapi_app.core.esi_client_class"


def _debug_messages(caplog) -> list[str]:
    """The ESI client's DEBUG records, filtered by level rather than substring.

    Matching on `caplog.text` alone would let a record emitted at any other level
    satisfy an assertion about a debug log.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == ESI_LOGGER and record.levelno == logging.DEBUG
    ]


def _ok_response(json_data, content: bytes = b"{}") -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = json_data
    response.content = content
    response.request = MagicMock()
    response.raise_for_status = MagicMock()
    return response


def _server_error_response(status_code: int = 503) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.request = MagicMock()
    return response


def _client_with_response(json_data, content: bytes = b"{}") -> ESIClient:
    response = _ok_response(json_data, content)
    http_client = MagicMock()
    http_client.get = AsyncMock(return_value=response)
    redis_client = MagicMock()
    redis_client.get = AsyncMock(return_value=None)
    redis_client.set = AsyncMock()
    return ESIClient(settings=MagicMock(), http_client=http_client, redis_client=redis_client)


def _client_with_get(get_mock: AsyncMock) -> ESIClient:
    http_client = MagicMock()
    http_client.get = get_mock
    redis_client = MagicMock()
    redis_client.get = AsyncMock(return_value=None)
    redis_client.set = AsyncMock()
    return ESIClient(settings=MagicMock(), http_client=http_client, redis_client=redis_client)


def _etag_response(
    status_code: int = 200,
    json_data=None,
    content: bytes = b"[]",
    headers: dict | None = None,
) -> MagicMock:
    """Build a response double for the paginated ETag path.

    `headers` is always a real dict: on a bare MagicMock `response.headers.get("ETag")`
    answers with a truthy mock, which silently fires the cache-write branch with a junk
    etag and makes `int(X-Pages)` raise. Pass `headers={}` to mean "no headers".
    """
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_data
    response.content = content
    response.headers = dict(headers or {})
    response.request = MagicMock()
    response.raise_for_status = MagicMock()
    return response


def _etag_client(
    get_mock: AsyncMock,
    cache: dict | None = None,
    rate_limit_wait_budget: float = RATE_LIMIT_SLEEP_CEILING,
) -> ESIClient:
    """Wire an ESIClient for the ETag path against a bytes-valued cache double.

    The ETag path's production client is `aioredis.from_url(...)` with the default
    `decode_responses=False`, and the cached-etag read calls `.decode()` — so seeded
    values are bytes and an unseeded key reads back as None.

    `rate_limit_wait_budget` defaults to the client's own default (the full
    RATE_LIMIT_SLEEP_CEILING) unless a test needs the request-scoped fail-fast budget.
    """
    store = dict(cache or {})
    http_client = MagicMock()
    http_client.get = get_mock
    redis_client = MagicMock()
    redis_client.get = AsyncMock(side_effect=lambda key: store.get(key))
    redis_client.set = AsyncMock()
    return ESIClient(
        settings=MagicMock(),
        http_client=http_client,
        redis_client=redis_client,
        rate_limit_wait_budget=rate_limit_wait_budget,
    )


async def test_get_universe_type_returns_the_object_not_its_keys():
    client = _client_with_response(TYPE_PAYLOAD)

    result = await client.get_universe_type(587)

    assert isinstance(result, dict)
    assert result["name"] == "Tristan"
    assert result["group_id"] == 25


async def test_get_universe_type_serves_from_cache_without_http():
    import json

    client = _client_with_response(TYPE_PAYLOAD)
    client.redis_client.get = AsyncMock(return_value=json.dumps(TYPE_PAYLOAD).encode())

    result = await client.get_universe_type(587)

    assert result["name"] == "Tristan"
    client.http_client.get.assert_not_called()


async def test_get_esi_object_rejects_non_object_payloads():
    client = _client_with_response(["type_id", "name", "group_id"])

    with pytest.raises(ESIRequestFailedError):
        await client.get_universe_group(25)


async def test_get_esi_object_retries_transient_5xx_then_succeeds():
    """A transient 5xx must be retried (mirroring the paginated helper), so a
    blip on /universe/types doesn't silently un-enrich a run's ship contracts."""
    get_mock = AsyncMock(side_effect=[_server_error_response(503), _ok_response(TYPE_PAYLOAD)])
    client = _client_with_get(get_mock)

    with patch("asyncio.sleep", new=AsyncMock()):
        result = await client.get_universe_type(587)

    assert result["name"] == "Tristan"
    assert get_mock.await_count == 2


async def test_get_esi_object_retries_network_errors_then_succeeds():
    """Network errors (timeout/connect) are transient too and must be retried."""
    get_mock = AsyncMock(
        side_effect=[httpx.ConnectError("boom"), _ok_response(TYPE_PAYLOAD)]
    )
    client = _client_with_get(get_mock)

    with patch("asyncio.sleep", new=AsyncMock()):
        result = await client.get_universe_type(587)

    assert result["name"] == "Tristan"
    assert get_mock.await_count == 2


async def test_get_esi_object_raises_after_exhausting_retries():
    """A persistent 5xx exhausts the 3 attempts and raises (never returns junk)."""
    get_mock = AsyncMock(return_value=_server_error_response(500))
    client = _client_with_get(get_mock)

    with patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(ESIRequestFailedError):
            await client.get_universe_type(587)

    assert get_mock.await_count == 3


async def test_get_esi_object_survives_cache_read_failure(caplog):
    """An unreachable cache degrades to a live fetch instead of failing the call."""
    client = _client_with_response(TYPE_PAYLOAD)
    client.redis_client.get = AsyncMock(side_effect=RuntimeError("valkey down"))

    with caplog.at_level("WARNING"):
        result = await client.get_universe_type(587)

    assert result["name"] == "Tristan"
    client.http_client.get.assert_awaited_once()
    assert "Object cache read failed for /v3/universe/types/587/: valkey down" in caplog.text


async def test_get_esi_object_survives_cache_write_failure(caplog):
    """A cache write that blows up must not lose the object already fetched."""
    client = _client_with_response(TYPE_PAYLOAD)
    client.redis_client.set = AsyncMock(side_effect=RuntimeError("valkey down"))

    with caplog.at_level("WARNING"):
        result = await client.get_universe_type(587)

    assert result["name"] == "Tristan"
    client.redis_client.set.assert_awaited_once()
    assert "Object cache write failed for /v3/universe/types/587/: valkey down" in caplog.text


async def test_etag_single_page_200_returns_data_and_stores_etag_and_body():
    body = b'[{"contract_id": 1}]'
    response = _etag_response(
        json_data=[{"contract_id": 1}], content=body, headers={"ETag": "etag-v1"}
    )
    client = _etag_client(AsyncMock(return_value=response))

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 1}]
    client.redis_client.set.assert_any_await(ETAG_KEY_PAGE_1, "etag-v1", ex=600)
    client.redis_client.set.assert_any_await(DATA_KEY_PAGE_1, body, ex=600)


async def test_200_without_etag_header_is_not_cached():
    """A page with data but no ETag is returned and neither key is written.

    Caching a body with no validator would strand it: a later conditional request
    has no etag to send, so the entry could never be revalidated — only served
    stale or evicted.
    """
    response = _etag_response(
        json_data=[{"contract_id": 1}], content=b'[{"contract_id": 1}]', headers={}
    )
    client = _etag_client(AsyncMock(return_value=response))

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 1}]
    client.redis_client.set.assert_not_awaited()


async def test_etag_304_serves_cached_body(caplog):
    get_mock = AsyncMock(return_value=_etag_response(status_code=304, headers={}))
    client = _etag_client(
        get_mock,
        cache={ETAG_KEY_PAGE_1: b"etag-v1", DATA_KEY_PAGE_1: b'[{"contract_id": 42}]'},
    )

    with caplog.at_level(logging.DEBUG, logger=ESI_LOGGER):
        data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 42}]
    assert get_mock.await_count == 1
    assert (
        "ETag cache hit for /v1/test/?page=1. Serving data from cache."
        in _debug_messages(caplog)
    )


async def test_etag_304_with_missing_cache_returns_empty():
    """A live etag whose cached body was evicted yields an empty page: the 304
    branch never falls through to the live-fetch branch to recover the body.

    The response double carries a body no real 304 would have, purely so a
    fall-through would produce visibly different data than the [] pinned here.
    """
    live_body = [{"contract_id": 999}]
    get_mock = AsyncMock(
        return_value=_etag_response(
            status_code=304,
            json_data=live_body,
            content=b'[{"contract_id": 999}]',
            headers={},
        )
    )
    client = _etag_client(get_mock, cache={ETAG_KEY_PAGE_1: b"etag-v1"})

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == []
    assert get_mock.await_count == 1


async def test_etag_sends_if_none_match_from_cached_etag():
    warm_get = AsyncMock(return_value=_etag_response(json_data=[], headers={}))
    warm_client = _etag_client(warm_get, cache={ETAG_KEY_PAGE_1: b'W/"deadbeef"'})

    await warm_client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert warm_get.await_args.kwargs["headers"]["If-None-Match"] == 'W/"deadbeef"'

    cold_get = AsyncMock(return_value=_etag_response(json_data=[], headers={}))
    cold_client = _etag_client(cold_get)

    await cold_client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert cold_get.await_args.kwargs["headers"]["If-None-Match"] == ""


async def test_expires_header_sets_cache_ttl():
    expires = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True
    )
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", "Expires": expires},
    )
    client = _etag_client(AsyncMock(return_value=response))

    await client.get_esi_data_with_etag_caching(ETAG_PATH)

    ttls = {call.kwargs["ex"] for call in client.redis_client.set.await_args_list}
    assert len(ttls) == 1, f"etag and body must share one TTL, got {ttls}"
    ttl = ttls.pop()
    # HTTP dates are whole seconds, so the derived delta truncates just under 90.
    assert 85 <= ttl <= 90, f"expected an Expires-derived TTL, got {ttl}"


async def test_malformed_expires_falls_back_to_600():
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", "Expires": "not-a-date"},
    )
    client = _etag_client(AsyncMock(return_value=response))

    await client.get_esi_data_with_etag_caching(ETAG_PATH)

    client.redis_client.set.assert_any_await(ETAG_KEY_PAGE_1, "etag-v1", ex=600)


async def test_past_expires_falls_back_to_600():
    """An already-elapsed Expires must not produce a zero or negative TTL."""
    expires = format_datetime(
        datetime.now(timezone.utc) - timedelta(seconds=90), usegmt=True
    )
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", "Expires": expires},
    )
    client = _etag_client(AsyncMock(return_value=response))

    await client.get_esi_data_with_etag_caching(ETAG_PATH)

    client.redis_client.set.assert_any_await(ETAG_KEY_PAGE_1, "etag-v1", ex=600)


def _ttl_of(client) -> int:
    """The single TTL both cache keys were written under.

    Asserting the etag and body share one TTL is part of the contract: a split
    would let the validator outlive its body (or vice versa), which is the
    evicted-body shape `test_etag_304_with_missing_cache_returns_empty` pins.
    """
    ttls = {call.kwargs["ex"] for call in client.redis_client.set.await_args_list}
    assert len(ttls) == 1, f"etag and body must share one TTL, got {ttls}"
    return ttls.pop()


async def _store_with_headers(headers: dict) -> ESIClient:
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", **headers},
    )
    client = _etag_client(AsyncMock(return_value=response))
    await client.get_esi_data_with_etag_caching(ETAG_PATH)
    return client


def _in_seconds(seconds: int) -> str:
    return format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds), usegmt=True)


async def test_cache_control_max_age_wins_over_expires():
    """Both headers present: max-age decides, per RFC 9111 and ESI's own guidance.

    ESI is converting routes to event-driven invalidation, after which Expires is
    emitted for back-compat only and no longer describes the cache's lifetime.
    """
    client = await _store_with_headers(
        {"Cache-Control": "public, max-age=120", "Expires": _in_seconds(90)}
    )

    assert _ttl_of(client) == 120


async def test_cache_control_max_age_alone_sets_ttl():
    client = await _store_with_headers({"Cache-Control": "public, max-age=300"})

    assert _ttl_of(client) == 300


async def test_cache_control_without_max_age_leaves_expires_in_charge():
    """Today's ESI shape on the routes we consume: a bare `Cache-Control: public`.

    It carries no freshness lifetime, so it must not displace Expires — otherwise
    every contracts page silently drops to the 600s default.
    """
    client = await _store_with_headers(
        {"Cache-Control": "public", "Expires": _in_seconds(90)}
    )

    # HTTP dates are whole seconds, so the derived delta truncates just under 90.
    assert 85 <= _ttl_of(client) <= 90


async def test_max_age_directive_name_is_case_insensitive():
    client = await _store_with_headers({"Cache-Control": "Public, Max-Age=300"})

    assert _ttl_of(client) == 300


async def test_no_store_prevents_caching():
    client = await _store_with_headers(
        {"Cache-Control": "no-store", "Expires": _in_seconds(90)}
    )

    client.redis_client.set.assert_not_awaited()


async def test_no_cache_still_stores():
    """`no-cache` requires revalidation before reuse, not refusal to store.

    Every read here is already a conditional request and the stored body is only
    served on a 304 — the origin's own confirmation that it is still current — so
    storing satisfies the directive. Dropping storage would forfeit the 304
    savings for nothing.
    """
    client = await _store_with_headers({"Cache-Control": "no-cache, max-age=300"})

    assert _ttl_of(client) == 300


async def test_zero_max_age_prevents_caching():
    client = await _store_with_headers(
        {"Cache-Control": "max-age=0", "Expires": _in_seconds(90)}
    )

    client.redis_client.set.assert_not_awaited()


async def test_malformed_max_age_falls_back_to_expires():
    client = await _store_with_headers(
        {"Cache-Control": "public, max-age=soon", "Expires": _in_seconds(90)}
    )

    assert 85 <= _ttl_of(client) <= 90


async def test_valueless_max_age_falls_back_to_expires():
    client = await _store_with_headers(
        {"Cache-Control": "public, max-age", "Expires": _in_seconds(90)}
    )

    assert 85 <= _ttl_of(client) <= 90


async def test_negative_max_age_falls_back_to_expires():
    """delta-seconds cannot be negative; an invalid directive is ignored, not obeyed."""
    client = await _store_with_headers(
        {"Cache-Control": "public, max-age=-30", "Expires": _in_seconds(90)}
    )

    assert 85 <= _ttl_of(client) <= 90


async def test_malformed_max_age_without_expires_falls_back_to_default():
    client = await _store_with_headers({"Cache-Control": "public, max-age=soon"})

    assert _ttl_of(client) == 600


async def test_age_reduces_the_max_age_ttl():
    """Remaining freshness is max-age minus Age — a shared upstream cache can hand
    us a response most of the way through its lifetime."""
    client = await _store_with_headers({"Cache-Control": "max-age=300", "Age": "100"})

    assert _ttl_of(client) == 200


async def test_age_exceeding_max_age_prevents_caching():
    client = await _store_with_headers({"Cache-Control": "max-age=300", "Age": "400"})

    client.redis_client.set.assert_not_awaited()


async def test_malformed_age_is_ignored():
    client = await _store_with_headers({"Cache-Control": "max-age=300", "Age": "old"})

    assert _ttl_of(client) == 300


async def test_pagination_follows_x_pages():
    page_1 = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-p1", "X-Pages": "2"},
    )
    page_2 = _etag_response(
        json_data=[{"contract_id": 2}],
        content=b'[{"contract_id": 2}]',
        headers={"ETag": "etag-p2", "X-Pages": "2"},
    )
    get_mock = AsyncMock(side_effect=[page_1, page_2])
    client = _etag_client(get_mock)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH, all_pages=True)

    assert data == [{"contract_id": 1}, {"contract_id": 2}]
    assert get_mock.await_count == 2
    assert [call.args[0] for call in get_mock.await_args_list] == [
        "/v1/test/?page=1",
        "/v1/test/?page=2",
    ]


async def test_pagination_stops_on_empty_page():
    """X-Pages claims a third page; the empty second page ends the walk anyway."""
    page_1 = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-p1", "X-Pages": "3"},
    )
    page_2 = _etag_response(json_data=[], content=b"[]", headers={"X-Pages": "3"})
    get_mock = AsyncMock(side_effect=[page_1, page_2])
    client = _etag_client(get_mock)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH, all_pages=True)

    assert data == [{"contract_id": 1}]
    assert get_mock.await_count == 2


async def test_404_with_ignore_404_ends_pagination_quietly(caplog):
    page_1 = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-p1", "X-Pages": "3"},
    )
    page_2 = _etag_response(status_code=404, headers={})
    get_mock = AsyncMock(side_effect=[page_1, page_2])
    client = _etag_client(get_mock)

    with caplog.at_level(logging.DEBUG, logger=ESI_LOGGER):
        data = await client.get_esi_data_with_etag_caching(
            ETAG_PATH, all_pages=True, ignore_404=True
        )

    assert data == [{"contract_id": 1}]
    assert get_mock.await_count == 2
    page_2.raise_for_status.assert_not_called()
    assert (
        "Received 404 for /v1/test/?page=2, treating as end of pages."
        in _debug_messages(caplog)
    )


async def test_204_ends_pagination(caplog):
    """204 is terminal regardless of ignore_404."""
    page_1 = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-p1", "X-Pages": "3"},
    )
    page_2 = _etag_response(status_code=204, content=b"", headers={})
    get_mock = AsyncMock(side_effect=[page_1, page_2])
    client = _etag_client(get_mock)

    with caplog.at_level(logging.DEBUG, logger=ESI_LOGGER):
        data = await client.get_esi_data_with_etag_caching(ETAG_PATH, all_pages=True)

    assert data == [{"contract_id": 1}]
    assert get_mock.await_count == 2
    page_2.raise_for_status.assert_not_called()
    assert (
        "Received 204 for /v1/test/?page=2, treating as end of pages."
        in _debug_messages(caplog)
    )


async def test_single_page_mode_ignores_x_pages():
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", "X-Pages": "5"},
    )
    get_mock = AsyncMock(return_value=response)
    client = _etag_client(get_mock)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 1}]
    assert get_mock.await_count == 1


async def test_retry_exhaustion_raises_esi_request_failed():
    """Three attempts separated by two exponential backoff waits.

    The delays are asserted from the patched sleep rather than from elapsed time:
    a wall-clock assertion would both slow the suite and flake under load.
    """
    get_mock = AsyncMock(return_value=_server_error_response(503))
    client = _etag_client(get_mock)

    sleep_mock = AsyncMock()
    with patch("asyncio.sleep", new=sleep_mock):
        with pytest.raises(ESIRequestFailedError) as excinfo:
            await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert excinfo.value.status_code == 503
    assert get_mock.await_count == 3
    # Two waits, not three: the final attempt is not followed by a backoff.
    assert [call.args[0] for call in sleep_mock.await_args_list] == [0.5, 1.0]


async def test_rate_limit_status_is_retried_and_honours_retry_after(monkeypatch):
    """420 and 429 mean 'come back later', not 'this contract failed'. Treating them as
    ordinary 4xx burns error budget and, under concurrency, turns one tripped limit into
    a sustained firehose that still records a successful run.

    Uses this module's _etag_response/_etag_client doubles — there is no httpx_mock here.
    """
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", fake_sleep)
    limited = _etag_response(status_code=429, headers={"Retry-After": "7"})
    ok = _etag_response(
        json_data=[{"record_id": 1, "type_id": 587}],
        content=b'[{"record_id": 1, "type_id": 587}]',
        headers={"ETag": "etag-ok", "X-Pages": "1"},
    )
    get_mock = AsyncMock(side_effect=[limited, ok])
    client = _etag_client(get_mock)

    items = await client.get_contract_items(777)

    assert [i["record_id"] for i in items] == [1]
    assert slept == [7], "Retry-After must drive the wait, not the fixed backoff schedule"


async def test_exhausted_rate_limit_retries_raise_after_backoff():
    """Three 429s with no Retry-After header exhaust the retry budget and raise, using
    the same fallback backoff schedule as a 5xx (no sleep after the final attempt) —
    the same failure shape exhausted 5xx retries produce.
    """
    get_mock = AsyncMock(return_value=_etag_response(status_code=429, headers={}))
    client = _etag_client(get_mock)

    sleep_mock = AsyncMock()
    with patch("asyncio.sleep", new=sleep_mock):
        with pytest.raises(ESIRequestFailedError) as excinfo:
            await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert excinfo.value.status_code == 429
    assert get_mock.await_count == 3
    assert [call.args[0] for call in sleep_mock.await_args_list] == [0.5, 1.0]


async def test_rate_limit_wait_is_clamped_to_ceiling():
    """A garbage-large numeric Retry-After ("1e9") clamps to RATE_LIMIT_SLEEP_CEILING
    (60s), the width of ESI's error-limit window. A non-finite one ("inf") takes a
    different branch — it fails the isfinite guard in _rate_limit_wait and falls back
    to the ordinary backoff schedule instead of reaching the clamp. Both hostile inputs
    must still land on a bounded, positive wait.
    """
    async def _sleeps_for(retry_after: str) -> list[float]:
        limited = _etag_response(status_code=429, headers={"Retry-After": retry_after})
        ok = _etag_response(
            json_data=[{"record_id": 1, "type_id": 587}],
            content=b'[{"record_id": 1, "type_id": 587}]',
            headers={"ETag": "etag-ok", "X-Pages": "1"},
        )
        get_mock = AsyncMock(side_effect=[limited, ok])
        client = _etag_client(get_mock)
        sleep_mock = AsyncMock()
        with patch("asyncio.sleep", new=sleep_mock):
            items = await client.get_contract_items(777)
        assert [i["record_id"] for i in items] == [1]
        return [call.args[0] for call in sleep_mock.await_args_list]

    assert await _sleeps_for("1e9") == [60.0]
    assert await _sleeps_for("inf") == [0.5]


async def test_rate_limit_wait_over_budget_fails_fast():
    """A request-scoped client with a tight wait budget must not sleep through ESI's
    cool-down — it fails fast with the same ESIRequestFailedError an exhausted retry
    budget would raise, so the caller maps it to a 502 immediately instead of holding
    the connection open for the full Retry-After.
    """
    limited = _etag_response(status_code=429, headers={"Retry-After": "7"})
    get_mock = AsyncMock(return_value=limited)
    client = _etag_client(get_mock, rate_limit_wait_budget=1.0)

    sleep_mock = AsyncMock()
    with patch("asyncio.sleep", new=sleep_mock):
        with pytest.raises(ESIRequestFailedError) as excinfo:
            await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert excinfo.value.status_code == 429
    assert get_mock.await_count == 1
    assert [call.args[0] for call in sleep_mock.await_args_list] == []


@pytest.mark.parametrize(
    "retry_after, expected_wait",
    [
        ("7", 7.0),                                # Retry-After drives the wait
        ("120", 60.0),                              # clamped to RATE_LIMIT_SLEEP_CEILING
        ("1e9", 60.0),                               # clamped to RATE_LIMIT_SLEEP_CEILING
        ("inf", 0.5),                                # non-finite -> isfinite guard -> fallback
        ("-inf", 0.5),                               # non-finite -> isfinite guard -> fallback
        ("nan", 0.5),                                # non-finite -> isfinite guard -> fallback
        ("-5", 0.5),                                 # parses, but non-positive -> fallback
        ("0", 0.5),                                  # parses, but non-positive -> fallback
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.5),      # not float-parseable -> fallback
        (None, 0.5),                                 # header absent -> fallback
        ("", 0.5),                                   # header present but empty -> fallback
    ],
)
async def test_rate_limit_wait_matrix(retry_after, expected_wait):
    assert _rate_limit_wait(retry_after, attempt=0, backoff_factor=0.5) == expected_wait


async def test_200_with_empty_body_treated_as_empty_page():
    """ESI answers 200 with an empty body; the content guard keeps that off json()."""
    response = _etag_response(
        json_data=[{"contract_id": 1}], content=b"", headers={"ETag": "etag-v1"}
    )
    client = _etag_client(AsyncMock(return_value=response))

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == []
    response.json.assert_not_called()
    client.redis_client.set.assert_not_awaited()


async def test_single_page_mode_never_reads_x_pages():
    """Single-page mode breaks before X-Pages is parsed, so an unparseable value
    is inert. Reordering the termination checks surfaces here as a ValueError."""
    response = _etag_response(
        json_data=[{"contract_id": 1}],
        content=b'[{"contract_id": 1}]',
        headers={"ETag": "etag-v1", "X-Pages": "garbage"},
    )
    get_mock = AsyncMock(return_value=response)
    client = _etag_client(get_mock)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 1}]
    assert get_mock.await_count == 1


async def test_empty_page_breaks_before_x_pages_is_parsed():
    """An empty page ends the walk before X-Pages is parsed, so an unparseable
    value is inert. Reordering the termination checks surfaces here as a ValueError."""
    response = _etag_response(json_data=[], content=b"[]", headers={"X-Pages": "garbage"})
    get_mock = AsyncMock(return_value=response)
    client = _etag_client(get_mock)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH, all_pages=True)

    assert data == []
    assert get_mock.await_count == 1


async def test_404_without_ignore_propagates_http_status_error():
    """With ignore_404 off, a 404 reaches raise_for_status and its
    httpx.HTTPStatusError propagates unchanged — the status is not translated
    into an ESI-level error, and nothing is cached for the failed page."""
    response = _etag_response(status_code=404, headers={})
    response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "Client error '404 Not Found'", request=response.request, response=response
    )
    client = _etag_client(AsyncMock(return_value=response))

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await client.get_esi_data_with_etag_caching(ETAG_PATH)

    response.raise_for_status.assert_called_once()
    assert excinfo.value.response.status_code == 404
    client.redis_client.set.assert_not_awaited()


async def test_redis_read_failure_propagates_on_etag_path():
    """This path has no cache-failure guard: an unreachable cache fails the call
    outright rather than degrading to a live fetch."""
    get_mock = AsyncMock(return_value=_etag_response(json_data=[], headers={}))
    client = _etag_client(get_mock)
    client.redis_client.get = AsyncMock(side_effect=RuntimeError("valkey down"))

    with pytest.raises(RuntimeError, match="valkey down"):
        await client.get_esi_data_with_etag_caching(ETAG_PATH)

    get_mock.assert_not_awaited()


async def test_malformed_cached_json_propagates():
    get_mock = AsyncMock(return_value=_etag_response(status_code=304, headers={}))
    client = _etag_client(
        get_mock,
        cache={ETAG_KEY_PAGE_1: b"etag-v1", DATA_KEY_PAGE_1: b"not-json"},
    )

    with pytest.raises(json.JSONDecodeError):
        await client.get_esi_data_with_etag_caching(ETAG_PATH)


async def test_malformed_200_json_propagates():
    """A decode failure escapes raw here, where _get_esi_object normalizes it to
    ESIRequestFailedError. The undecodable body must not reach the cache."""
    body = "<html>bad gateway</html>"
    response = _etag_response(content=body.encode(), headers={"ETag": "etag-v1"})
    response.json.side_effect = json.JSONDecodeError("Expecting value", body, 0)
    client = _etag_client(AsyncMock(return_value=response))

    with pytest.raises(json.JSONDecodeError):
        await client.get_esi_data_with_etag_caching(ETAG_PATH)

    client.redis_client.set.assert_not_awaited()


async def test_etag_path_tolerates_str_valued_redis_client():
    """A `decode_responses=True` cache client hands back str, not bytes.

    The conditional-request header must carry the cached etag through verbatim
    for either representation, so the ETag path stays correct whichever cache
    client it is wired to.
    """
    get_mock = AsyncMock(
        return_value=_etag_response(
            json_data=[{"contract_id": 1}],
            content=b'[{"contract_id": 1}]',
            headers={},
        )
    )
    store = {ETAG_KEY_PAGE_1: "an-etag-as-str"}
    http_client = MagicMock()
    http_client.get = get_mock
    redis_client = MagicMock()
    redis_client.get = AsyncMock(side_effect=lambda key: store.get(key))
    redis_client.set = AsyncMock()
    client = ESIClient(settings=MagicMock(), http_client=http_client, redis_client=redis_client)

    data = await client.get_esi_data_with_etag_caching(ETAG_PATH)

    assert data == [{"contract_id": 1}]
    assert get_mock.await_args.kwargs["headers"]["If-None-Match"] == "an-etag-as-str"


async def test_get_contract_items_fetches_every_page():
    """A contract with more items than one page must return all of them.

    TEST-4: a single-page fixture cannot detect truncation, so this crosses the
    boundary. Truncation is silent — the caller sees a short, plausible list.
    """
    page_1 = _etag_response(
        json_data=[{"record_id": 1, "type_id": 587}],
        content=b'[{"record_id": 1, "type_id": 587}]',
        headers={"ETag": "etag-p1", "X-Pages": "3"},
    )
    page_2 = _etag_response(
        json_data=[{"record_id": 2, "type_id": 588}],
        content=b'[{"record_id": 2, "type_id": 588}]',
        headers={"ETag": "etag-p2", "X-Pages": "3"},
    )
    page_3 = _etag_response(
        json_data=[{"record_id": 3, "type_id": 589}],
        content=b'[{"record_id": 3, "type_id": 589}]',
        headers={"ETag": "etag-p3", "X-Pages": "3"},
    )
    get_mock = AsyncMock(side_effect=[page_1, page_2, page_3])
    client = _etag_client(get_mock)

    items = await client.get_contract_items(999)

    assert [i["record_id"] for i in items] == [1, 2, 3]
    assert get_mock.await_count == 3
    assert [call.args[0] for call in get_mock.await_args_list] == [
        "/v1/contracts/public/items/999/?page=1",
        "/v1/contracts/public/items/999/?page=2",
        "/v1/contracts/public/items/999/?page=3",
    ]


# --- contract item pages: complete or raise ---------------------------------
# Enrichment stamps a contract COMPLETED from whatever this call returns and never
# asks again, so a prefix of the advertised pages is a permanent loss. Every case
# below either returns all advertised rows or raises.

ITEM_CONTRACT_ID = 999
ITEM_ROWS = [{"record_id": n, "type_id": 587} for n in (41, 42, 43)]


class _NoCacheAccess:
    """A Redis client for which touching any operation at all is the failure."""

    def __getattr__(self, name):
        raise AssertionError(f"item fetch accessed Redis: {name}")


class _EmptyRecordingCache:
    """A Redis client that holds nothing and lists the operations asked of it.

    A walk that does consult the cache can still reach a later page through this one,
    so a late-page case fails on the prefix it returns rather than on page 1.
    """

    def __init__(self):
        self.ops: list[tuple[str, str]] = []

    async def get(self, key):
        self.ops.append(("get", key))
        return None

    async def set(self, key, value, ex=None):
        self.ops.append(("set", key))


def _item_page_url(page: int) -> str:
    return (
        "https://esi.evetech.net/v1/contracts/public/items/"
        f"{ITEM_CONTRACT_ID}/?page={page}"
    )


def _item_settings() -> Settings:
    return Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/x",
        CACHE_URL="redis://localhost:6379/9",
        ESI_USER_AGENT="hangar-bay-tests",
    )


async def _fetch_items(
    respond, redis_client
) -> tuple[list[dict] | ESIRequestFailedError, list[httpx.Request]]:
    """Run get_contract_items over `respond`, returning (rows or ESI error, requests sent).

    `respond` is called with the page number and returns that page's httpx.Response.
    """
    settings = _item_settings()
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(int(request.url.params["page"]))

    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net",
        headers=ESIClient.default_headers(settings),
        transport=httpx.MockTransport(handle),
    ) as http_client:
        client = ESIClient(settings, http_client, redis_client)
        try:
            return await client.get_contract_items(ITEM_CONTRACT_ID), requests
        except ESIRequestFailedError as exc:
            return exc, requests


def _assert_unconditional_item_requests(requests: list[httpx.Request], pages: list[int]):
    """Exactly these pages were asked for, in order, each identified and unconditional."""
    settings = _item_settings()
    assert [str(request.url) for request in requests] == [_item_page_url(n) for n in pages]
    for request in requests:
        assert "if-none-match" not in request.headers
        assert "if-modified-since" not in request.headers
        assert request.headers["x-compatibility-date"] == settings.ESI_COMPATIBILITY_DATE
        assert request.headers["user-agent"] == settings.ESI_USER_AGENT


def _three_pages_except(bad_page: int, **bad_response):
    """Serve ITEM_ROWS one per page, with `bad_response` in place of page `bad_page`."""

    def respond(page: int) -> httpx.Response:
        if page == bad_page:
            return httpx.Response(**bad_response)
        return httpx.Response(200, json=[ITEM_ROWS[page - 1]], headers={"X-Pages": "3"})

    return respond


async def test_item_pages_do_not_use_conditional_headers_or_redis():
    """Every advertised page, in order, with no cache read, write or validator."""
    rows, requests = await _fetch_items(
        lambda page: httpx.Response(
            200,
            json=[ITEM_ROWS[page - 1]],
            headers={"X-Pages": "3", "ETag": f"etag-p{page}"},
        ),
        _NoCacheAccess(),
    )

    assert rows == ITEM_ROWS
    _assert_unconditional_item_requests(requests, [1, 2, 3])


@pytest.mark.parametrize(
    "only_page",
    [
        pytest.param({"status_code": 200, "json": [], "headers": {"X-Pages": "1"}}, id="empty-array"),
        # A 204 means the contract expired or was just accepted; it carries no body
        # and no X-Pages, and neither may be demanded of it.
        pytest.param({"status_code": 204}, id="no-content"),
    ],
)
async def test_a_contract_with_no_items_returns_an_empty_list(only_page):
    rows, requests = await _fetch_items(
        lambda page: httpx.Response(**only_page), _NoCacheAccess()
    )

    assert rows == []
    _assert_unconditional_item_requests(requests, [1])


_ROW = [{"record_id": 44, "type_id": 587}]
_THREE = {"X-Pages": "3"}

# (response in place of the page, status the error carries, type of the parser cause)
_UNUSABLE_ITEM_PAGES = [
    pytest.param({"status_code": 304, "headers": _THREE}, 304, None, id="not-modified"),
    pytest.param({"status_code": 404, "json": {"error": "gone"}}, 404, None, id="not-found"),
    pytest.param({"status_code": 403, "json": {"error": "no"}}, 403, None, id="forbidden"),
    pytest.param(
        {"status_code": 206, "json": _ROW, "headers": _THREE}, 206, None, id="partial-content"
    ),
    pytest.param({"status_code": 200, "json": _ROW}, 200, TypeError, id="x-pages-missing"),
    pytest.param(
        {"status_code": 200, "json": _ROW, "headers": {"X-Pages": ""}},
        200, ValueError, id="x-pages-empty",
    ),
    pytest.param(
        {"status_code": 200, "json": _ROW, "headers": {"X-Pages": "three"}},
        200, ValueError, id="x-pages-not-an-integer",
    ),
    pytest.param(
        {"status_code": 200, "json": _ROW, "headers": {"X-Pages": "0"}},
        200, None, id="x-pages-zero",
    ),
    pytest.param(
        {"status_code": 200, "json": _ROW, "headers": {"X-Pages": "-1"}},
        200, None, id="x-pages-negative",
    ),
    pytest.param(
        {"status_code": 200, "content": b"", "headers": _THREE},
        200, json.JSONDecodeError, id="empty-body",
    ),
    pytest.param(
        {"status_code": 200, "content": b"<html>bad gateway</html>", "headers": _THREE},
        200, json.JSONDecodeError, id="invalid-json",
    ),
    pytest.param(
        {"status_code": 200, "content": b"null", "headers": _THREE}, 200, None, id="json-null"
    ),
    pytest.param(
        {"status_code": 200, "json": _ROW[0], "headers": _THREE}, 200, None, id="json-object"
    ),
    pytest.param({"status_code": 200, "json": 7, "headers": _THREE}, 200, None, id="json-scalar"),
    pytest.param(
        {"status_code": 200, "json": [*_ROW, 45], "headers": _THREE},
        200, None, id="array-holding-a-non-object",
    ),
    pytest.param(
        {"status_code": 200, "json": [], "headers": _THREE}, 200, None, id="empty-array-of-several"
    ),
]


async def _assert_item_fetch_stops_at(page: int, response: dict, status: int, cause):
    cache = _EmptyRecordingCache()

    outcome, requests = await _fetch_items(_three_pages_except(page, **response), cache)

    assert isinstance(outcome, ESIRequestFailedError), f"returned a prefix: {outcome!r}"
    assert outcome.status_code == status
    assert f"/v1/contracts/public/items/{ITEM_CONTRACT_ID}/?page={page}" in outcome.message
    if cause is None:
        assert outcome.__cause__ is None
    else:
        assert isinstance(outcome.__cause__, cause)
    _assert_unconditional_item_requests(requests, list(range(1, page + 1)))
    assert cache.ops == []


@pytest.mark.parametrize("page", [1, 3])
@pytest.mark.parametrize("response, status, cause", _UNUSABLE_ITEM_PAGES)
async def test_an_unusable_item_page_fails_the_whole_fetch(page, response, status, cause):
    """First page or last, the fetch raises — rows already read are never returned."""
    await _assert_item_fetch_stops_at(page, response, status, cause)


@pytest.mark.parametrize("page", [2, 3])
@pytest.mark.parametrize(
    "response, status",
    [
        pytest.param({"status_code": 204}, 204, id="no-content"),
        pytest.param(
            {"status_code": 200, "json": _ROW, "headers": {"X-Pages": "4"}}, 200, id="total-grew"
        ),
        # On page 2 this is the total that would end the walk there, one page early.
        pytest.param(
            {"status_code": 200, "json": _ROW, "headers": {"X-Pages": "2"}}, 200, id="total-shrank"
        ),
    ],
)
async def test_a_later_item_page_contradicting_the_first_fails_the_fetch(page, response, status):
    """These are acceptable on page 1 and prove a changed contract after it."""
    await _assert_item_fetch_stops_at(page, response, status, cause=None)


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param([[1, 2], [1, 2]], id="page-parameter-ignored"),
        pytest.param([[1, 2], [2, 3]], id="pages-shifted"),
        pytest.param([[1, 1]], id="within-one-page"),
    ],
)
async def test_a_repeated_item_record_fails_the_fetch(pages):
    """A page count cannot vouch for rows: a repeat stands where another item should be."""
    outcome, requests = await _fetch_items(
        lambda page: httpx.Response(
            200,
            json=[{"record_id": n, "type_id": 587} for n in pages[page - 1]],
            headers={"X-Pages": str(len(pages))},
        ),
        _NoCacheAccess(),
    )

    assert isinstance(outcome, ESIRequestFailedError), f"returned repeated rows: {outcome!r}"
    assert str(ITEM_CONTRACT_ID) in outcome.message
    _assert_unconditional_item_requests(requests, list(range(1, len(pages) + 1)))


@pytest.mark.parametrize("page", [1, 3])
@pytest.mark.parametrize("status", [420, 429, 503])
async def test_a_transient_item_page_failure_is_retried_then_raises(page, status, caplog):
    """Item pages keep the shared bounded retry: three attempts at the failing page."""
    cache = _EmptyRecordingCache()
    sleep_mock = AsyncMock()

    with patch("asyncio.sleep", new=sleep_mock), caplog.at_level("WARNING"):
        outcome, requests = await _fetch_items(
            _three_pages_except(page, status_code=status), cache
        )

    assert isinstance(outcome, ESIRequestFailedError), f"returned a prefix: {outcome!r}"
    assert outcome.status_code == status
    _assert_unconditional_item_requests(requests, [*range(1, page), page, page, page])
    assert [call.args[0] for call in sleep_mock.await_args_list] == [0.5, 1.0]
    assert len(caplog.records) == 3
    assert all(
        f"/items/{ITEM_CONTRACT_ID}/?page={page} " in record.getMessage()
        and str(status) in record.getMessage()
        for record in caplog.records
    )
    assert cache.ops == []


async def test_an_item_page_recovers_within_the_retry_budget():
    """A blip on a late page costs a retry, not the contract."""
    page_3_attempts = 0

    def respond(page: int) -> httpx.Response:
        nonlocal page_3_attempts
        if page == 3:
            page_3_attempts += 1
            if page_3_attempts == 1:
                return httpx.Response(503)
        return httpx.Response(200, json=[ITEM_ROWS[page - 1]], headers={"X-Pages": "3"})

    with patch("asyncio.sleep", new=AsyncMock()):
        rows, requests = await _fetch_items(respond, _NoCacheAccess())

    assert rows == ITEM_ROWS
    _assert_unconditional_item_requests(requests, [1, 2, 3, 3])


# --- request counting -------------------------------------------------------
# ESI charges its error budget per HTTP attempt, so the counter must see every attempt,
# retries included, whatever the attempt came to.

ESI_REQUESTS = "hangar_bay_esi_requests_total"
ESI_ROUTES = {
    "contract_items", "region_contracts", "universe_static", "universe_resolve",
    "market_orders", "market_prices", "other",
}
ESI_OUTCOMES = {
    "ok", "not_modified", "client_error", "rate_limited", "server_error", "network_error",
}


def _request_counts(caller: str = "ingestion") -> dict[tuple[str, str], float]:
    """The request counter for one caller, keyed (route, outcome), over every series.

    Routes and outcomes outside the documented sets are read too, so an attempt filed
    under an unexpected label shows up as a difference instead of going unseen.
    """
    return {
        (route, outcome): metric_value(ESI_REQUESTS, route=route, caller=caller, outcome=outcome)
        for route in ESI_ROUTES | label_values(ESI_REQUESTS, "route")
        for outcome in ESI_OUTCOMES | label_values(ESI_REQUESTS, "outcome")
    }


def _counted_since(
    before: dict[tuple[str, str], float], caller: str = "ingestion"
) -> dict[tuple[str, str], float]:
    """Only the (route, outcome) series that moved since `before`, and by how much."""
    return {
        key: value - before.get(key, 0.0)
        for key, value in _request_counts(caller).items()
        if value != before.get(key, 0.0)
    }


@asynccontextmanager
async def _client_over(respond, **client_kwargs):
    """An ESIClient whose requests are answered by `respond(request)`."""
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(respond)
    ) as http_client:
        yield ESIClient(_item_settings(), http_client, _EmptyRecordingCache(), **client_kwargs)


async def test_each_http_attempt_is_counted_including_retries(caplog):
    """Two 503s and then a 200 are three attempts, and ESI charges the two failures."""
    responses = [
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json=[ITEM_ROWS[0]], headers={"X-Pages": "1"}),
    ]
    before = _request_counts()

    with patch("fastapi_app.core.esi_client_class.asyncio.sleep", new=AsyncMock()):
        async with _client_over(lambda request: responses.pop(0)) as client:
            assert await client.get_contract_items(ITEM_CONTRACT_ID) == [ITEM_ROWS[0]]

    assert _counted_since(before) == {
        ("contract_items", "server_error"): 2,
        ("contract_items", "ok"): 1,
    }
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        "ESI request to /v1/contracts/public/items/999/?page=1 failed with status 503. "
        f"Attempt {n}/3."
        for n in (1, 2)
    ]


@pytest.mark.parametrize(
    "status, outcome",
    [
        (200, "ok"),
        (204, "ok"),
        (304, "not_modified"),
        (400, "client_error"),
        (403, "client_error"),
        (404, "client_error"),
        (420, "rate_limited"),
        (429, "rate_limited"),
        (500, "server_error"),
        (520, "server_error"),
    ],
)
async def test_esi_outcome_label_matrix(status, outcome):
    assert esi_outcome_label(status) == outcome


async def test_network_errors_are_counted_and_still_raised(caplog):
    """An attempt that never got a response is still an attempt, and counting it must
    not change what the retry loop sees: three timeouts, then the usual error."""

    def time_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer", request=request)

    before = _request_counts()

    with patch("fastapi_app.core.esi_client_class.asyncio.sleep", new=AsyncMock()):
        async with _client_over(time_out) as client:
            with pytest.raises(ESIRequestFailedError) as excinfo:
                await client.get_contract_items(ITEM_CONTRACT_ID)

    path = f"/v1/contracts/public/items/{ITEM_CONTRACT_ID}/?page=1"
    assert (excinfo.value.status_code, excinfo.value.message) == (
        0, f"Network error for {path}: no answer",
    )
    assert _counted_since(before) == {("contract_items", "network_error"): 3}
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        f"Network error for {path} on attempt {n}/3: no answer" for n in (1, 2, 3)
    ]


async def test_an_error_the_retry_loop_does_not_handle_is_counted_once_and_propagates():
    """The retry loop catches two transport errors only. Any other must reach the
    caller as itself, having been counted as the one attempt it was."""

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("connection dropped", request=request)

    before = _request_counts()

    async with _client_over(drop) as client:
        with pytest.raises(httpx.RemoteProtocolError, match="connection dropped"):
            await client.get_contract_items(ITEM_CONTRACT_ID)

    assert _counted_since(before) == {("contract_items", "network_error"): 1}


async def test_name_resolution_posts_are_counted_per_chunk():
    """1,001 ids are two requests; each id must also still go out exactly once."""
    posted: list[list[int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)
        posted.append(ids)
        return httpx.Response(200, json=[{"id": i, "name": f"Name {i}"} for i in ids])

    before = _request_counts()

    async with _client_over(respond) as client:
        names = await client.resolve_ids_to_names(list(range(1, 1002)))

    assert _counted_since(before) == {("universe_resolve", "ok"): 2}
    assert posted == [list(range(1, 1001)), [1001]]
    assert names == {i: f"Name {i}" for i in range(1, 1002)}


ID_IN_PATH = 60003760


@pytest.mark.parametrize(
    "call, route",
    [
        (lambda c: c.get_public_contracts(ID_IN_PATH), "region_contracts"),
        (lambda c: c.get_contract_items(ID_IN_PATH), "contract_items"),
        (lambda c: c.get_universe_type(ID_IN_PATH), "universe_static"),
        (lambda c: c.get_universe_group(ID_IN_PATH), "universe_static"),
        (lambda c: c.get_universe_category(ID_IN_PATH), "universe_static"),
        (lambda c: c.get_universe_station(ID_IN_PATH), "universe_static"),
        (lambda c: c.resolve_ids_to_names([ID_IN_PATH]), "universe_resolve"),
        (lambda c: c.resolve_names(["Rifter"]), "universe_resolve"),
        (lambda c: c.get_region_orders_page(ID_IN_PATH, 1), "market_orders"),
        (lambda c: c.get_market_prices(), "market_prices"),
        (lambda c: c.get_esi_data_with_etag_caching(f"/v1/killmails/{ID_IN_PATH}/"), "other"),
    ],
)
async def test_route_label_never_contains_an_id(call, route):
    """A label holding an id would mint one time series per contract, for ever. Every
    fetch the client offers must therefore land on a fixed label."""

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(("/v1/contracts/", "/v1/killmails/", "/v1/markets/")):
            row = {**ITEM_ROWS[0], "contract_id": ITEM_CONTRACT_ID}
            return httpx.Response(200, json=[row], headers={"X-Pages": "1"})
        return httpx.Response(200, json=[] if path == "/v3/universe/names/" else {"name": "x"})

    before = _request_counts("request")

    async with _client_over(respond, caller="request") as client:
        await call(client)

    assert _counted_since(before, "request") == {(route, "ok"): 1}
    assert label_values(ESI_REQUESTS, "route") <= ESI_ROUTES


async def test_route_label_ignores_the_version_prefix():
    """A route-version bump must not move a route's requests to another series."""
    assert esi_route_label("/contracts/public/items/1/?page=2") == "contract_items"
    assert esi_route_label("/v12/contracts/public/10000002/?page=2") == "region_contracts"


# --- region sweeps: one whole generation, or a failure ----------------------
# A contract missing from a returned list is taken as delisted and leaves the site. So a
# sweep must return every contract of one ESI generation or raise: a raise leaves the
# region's contracts as they were.

SWEEP_REGION = 10000002
ESI_NOW = datetime(2026, 12, 22, 14, 10, 0, tzinfo=timezone.utc)
GENERATION_1 = "Tue, 22 Dec 2026 14:05:41 GMT"
GENERATION_2 = "Tue, 22 Dec 2026 14:35:41 GMT"
# Exactly what ESI answers for a page past the end (probed live 2026-12-22).
PAGE_GONE = {"status_code": 404, "json": {"error": "Requested page does not exist!"}}


def _contract_page(
    contract_ids: list[int],
    pages: int | str,
    *,
    last_modified: str | None = GENERATION_1,
    fresh_for: float | None = 1200,
    answered_at: datetime = ESI_NOW,
    **extra_headers: str,
) -> httpx.Response:
    """A region page with the headers the live route sends. None leaves a header out."""
    headers = {
        "X-Pages": str(pages),
        "Cache-Control": "public",
        "Date": format_datetime(answered_at, usegmt=True),
        **extra_headers,
    }
    if last_modified is not None:
        headers["Last-Modified"] = last_modified
    if fresh_for is not None:
        headers["Expires"] = format_datetime(
            answered_at + timedelta(seconds=fresh_for), usegmt=True
        )
    return httpx.Response(200, json=[{"contract_id": i} for i in contract_ids], headers=headers)


async def _sweep(
    script: list[tuple[int, httpx.Response]],
) -> tuple[list[int] | Exception, list[float]]:
    """Sweep a region over `script`: the (page, response) pairs ESI serves, in order.

    Returns (contract ids or the error raised, seconds slept). Asking for any page out
    of the scripted order, or leaving part of the script unread, fails the test, and so
    do a conditional header and any Redis access.
    """
    remaining = list(script)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/contracts/public/{SWEEP_REGION}/"
        assert "if-none-match" not in request.headers
        assert "if-modified-since" not in request.headers
        requested = int(request.url.params["page"])
        assert remaining, f"page {requested} was asked for after the script ended"
        page, response = remaining.pop(0)
        assert requested == page
        return response

    sleep = AsyncMock()
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(respond)
    ) as http_client:
        client = ESIClient(_item_settings(), http_client, _NoCacheAccess())
        with patch("fastapi_app.core.esi_client_class.asyncio.sleep", new=sleep):
            try:
                rows = await client.get_public_contracts(SWEEP_REGION)
                outcome = [row["contract_id"] for row in rows]
            except ESIRequestFailedError as error:
                outcome = error
    assert remaining == [], "the sweep stopped before reading every scripted page"
    return outcome, [call.args[0] for call in sleep.await_args_list]


def _loud_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def _whole_sweep(first_id: int, last_modified: str) -> list[tuple[int, httpx.Response]]:
    """Two pages of one generation, holding first_id and first_id + 1."""
    return [
        (1, _contract_page([first_id], 2, last_modified=last_modified)),
        (2, _contract_page([first_id + 1], 2, last_modified=last_modified)),
    ]


async def test_region_sweep_returns_every_page_of_one_generation(caplog):
    result = await _sweep([
        (1, _contract_page([11, 12], 3)),
        (2, _contract_page([13, 14], 3)),
        (3, _contract_page([15], 3)),
    ])

    assert result == ([11, 12, 13, 14, 15], [])
    assert _loud_messages(caplog) == []


async def test_a_region_with_no_contracts_is_an_empty_list_not_a_failure(caplog):
    """The live answer for an empty region is 200, an empty array and one page."""
    assert await _sweep([(1, _contract_page([], 1))]) == ([], [])
    assert _loud_messages(caplog) == []


async def test_a_generation_change_mid_sweep_restarts_the_sweep(caplog):
    """Pages of two generations do not fit together: a contract can sit on both, or on
    neither. The rows read before the change must not survive into the result."""
    result = await _sweep([
        (1, _contract_page([11], 2)),
        (2, _contract_page([12], 2, last_modified=GENERATION_2)),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [])
    assert _loud_messages(caplog) == [
        "Sweep 1/3 of /v1/contracts/public/10000002/ was inconsistent: Page 2 of "
        "/v1/contracts/public/10000002/ is from another generation than the pages before it"
    ]


async def test_a_sweep_that_never_settles_raises(caplog):
    """Three attempts, then the region fails; no attempt's rows are ever returned."""
    torn = [
        (1, _contract_page([11], 2)),
        (2, _contract_page([12], 2, last_modified=GENERATION_2)),
    ]

    outcome, slept = await _sweep([*torn, *torn, *torn])

    assert isinstance(outcome, ESISweepInconsistentError)
    assert slept == []
    # The last inconsistency is the caller's to report, so only two restarts are logged.
    assert [message.split(" of ")[0] for message in _loud_messages(caplog)] == [
        "Sweep 1/3", "Sweep 2/3",
    ]


@pytest.mark.parametrize(
    "middle_page",
    [
        pytest.param(lambda: _contract_page([], 3), id="empty"),
        pytest.param(lambda: httpx.Response(204), id="204"),
        pytest.param(lambda: httpx.Response(304), id="304"),
        pytest.param(lambda: httpx.Response(**PAGE_GONE), id="404"),
    ],
)
async def test_a_missing_middle_page_never_truncates_the_list(middle_page):
    """Each of these once read as the end of the list, which hid every contract from
    there on. They mean the list changed under the sweep, so it starts again."""
    result = await _sweep([
        (1, _contract_page([11], 3)),
        (2, middle_page()),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [])


async def test_a_changed_page_total_restarts_the_sweep():
    """The same Last-Modified throughout, so only the page total can give it away."""
    result = await _sweep([
        (1, _contract_page([11], 3)),
        (2, _contract_page([12], 2)),
        *_whole_sweep(21, GENERATION_1),
    ])

    assert result == ([21, 22], [])


async def test_a_later_page_that_loses_last_modified_restarts_the_sweep():
    """Page 1 named its generation, so a page that names none cannot be matched to it."""
    result = await _sweep([
        (1, _contract_page([11], 2)),
        (2, _contract_page([12], 2, last_modified=None)),
        *_whole_sweep(21, GENERATION_1),
    ])

    assert result == ([21, 22], [])


async def test_an_empty_first_page_that_advertises_more_restarts_the_sweep():
    """An empty page 1 means an empty region only when it is also the last page."""
    result = await _sweep([(1, _contract_page([], 2)), *_whole_sweep(21, GENERATION_1)])

    assert result == ([21, 22], [])


@pytest.mark.parametrize(
    "first_page, status",
    [
        pytest.param({"status_code": 204}, 204, id="204"),
        pytest.param({"status_code": 304}, 304, id="304"),
        pytest.param(PAGE_GONE, 404, id="404"),
        pytest.param({"status_code": 200, "json": []}, 200, id="no-page-total"),
        pytest.param(
            {"status_code": 200, "text": "<html>", "headers": {"X-Pages": "1"}}, 200, id="not-json"
        ),
    ],
)
async def test_an_unusable_first_page_fails_the_region_at_once(first_page, status):
    """None of these is how ESI says "no contracts here", so none may read as that. A
    second attempt would not help either: nothing contradicts an earlier page."""
    outcome, _ = await _sweep([(1, httpx.Response(**first_page))])

    assert type(outcome) is ESIRequestFailedError
    assert outcome.status_code == status


async def test_a_refused_later_page_fails_the_region_without_restarting_it():
    """Unlike a 404, a 403 says nothing about the list having changed, and every repeat
    is charged to ESI's error budget."""
    outcome, _ = await _sweep([
        (1, _contract_page([11], 2)),
        (2, httpx.Response(403, json={"error": "Forbidden"})),
    ])

    assert type(outcome) is ESIRequestFailedError
    assert outcome.status_code == 403


async def test_an_outage_mid_sweep_fails_the_region_without_restarting_it():
    """The retry budget is already spent on the page. Reading 31 good pages again to
    reach the same outage would triple the load on an ESI that is struggling."""
    outage = [(2, httpx.Response(503))] * 3

    outcome, slept = await _sweep([(1, _contract_page([11], 2)), *outage])

    assert type(outcome) is ESIRequestFailedError
    assert outcome.status_code == 503
    assert slept == [0.5, 1.0]  # the page's own backoff, nothing else


@pytest.mark.parametrize("seconds_left, wait", [(0, 2.0), (10, 12.0), (30, 32.0)])
async def test_a_sweep_starting_near_expiry_waits_it_out(seconds_left, wait):
    """Reading on would straddle the refresh. Page 1 is read again after it, so the
    sweep starts on the new generation."""
    result = await _sweep([
        (1, _contract_page([11], 2, fresh_for=seconds_left)),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [wait])


async def test_a_sweep_starting_clear_of_expiry_does_not_wait():
    result = await _sweep([
        (1, _contract_page([11], 2, fresh_for=31)),
        (2, _contract_page([12], 2, fresh_for=30)),
    ])

    assert result == ([11, 12], [])


async def test_a_single_page_region_never_waits_for_expiry():
    """One page cannot straddle anything, however close it is to expiring."""
    assert await _sweep([(1, _contract_page([11], 1, fresh_for=5))]) == ([11], [])


async def test_a_page_still_near_expiry_after_the_wait_is_swept_anyway():
    """One wait per sweep: a lifetime that never moves on must not stall ingestion."""
    result = await _sweep([
        (1, _contract_page([11], 2, fresh_for=5)),
        (1, _contract_page([11], 2, fresh_for=5)),
        (2, _contract_page([12], 2, fresh_for=5)),
    ])

    assert result == ([11, 12], [7.0])


@pytest.mark.parametrize("clock_skew", [timedelta(hours=-1), timedelta(0), timedelta(hours=1)])
async def test_expiry_uses_the_response_date_not_the_local_clock(clock_skew):
    """Both ends of the interval come from ESI, so our own clock cannot shift it."""
    answered_at = datetime.now(timezone.utc) + clock_skew
    result = await _sweep([
        (1, _contract_page([11], 2, fresh_for=10, answered_at=answered_at)),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [12.0])


async def test_max_age_less_age_takes_precedence_over_expires():
    """ESI-2: on a route converted to event-driven caching, Expires stops meaning
    anything. 100 - 90 = 10 seconds are left here, whatever Expires says."""
    result = await _sweep([
        (1, _contract_page(
            [11], 2, fresh_for=1200, **{"Cache-Control": "public, max-age=100", "Age": "90"}
        )),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [12.0])


@pytest.mark.parametrize("expires", ["", "0", "soon", "Tue, 22 Dec 2026 14:09:00 GMT"])
async def test_an_unreadable_or_elapsed_expiry_never_delays_a_sweep(expires):
    """The wait is a courtesy to the next pages. With nothing sound to wait for, the
    Last-Modified check is still there to catch a straddle."""
    result = await _sweep([
        (1, _contract_page([11], 2, **{"Expires": expires}, fresh_for=None)),
        (2, _contract_page([12], 2)),
    ])

    assert result == ([11, 12], [])


REPEATED_CONTRACTS = [
    pytest.param([12, 13], id="one-contract-on-both-pages"),
    pytest.param([11, 12], id="page-served-twice"),
    pytest.param([13, 13], id="twice-on-one-page"),
]


@pytest.mark.parametrize("second_page", REPEATED_CONTRACTS)
async def test_a_contract_seen_twice_in_a_sweep_restarts_it(second_page, caplog):
    """Dropping the copy would leave a list that looks whole: whatever the second page
    should have held is missing, though the page total and the generation both agree."""
    result = await _sweep([
        (1, _contract_page([11, 12], 2)),
        (2, _contract_page(second_page, 2)),
        *_whole_sweep(21, GENERATION_1),
    ])

    assert result == ([21, 22], [])
    assert _loud_messages(caplog) == [
        "Sweep 1/3 of /v1/contracts/public/10000002/ was inconsistent: "
        "Repeated contracts in /v1/contracts/public/10000002/"
    ]


async def test_a_sweep_that_repeats_contracts_every_time_raises():
    outcome, slept = await _sweep([
        (1, _contract_page([11, 12], 2)),
        (2, _contract_page([11, 12], 2)),
    ] * 3)

    assert isinstance(outcome, ESISweepInconsistentError)
    assert slept == []


UNVERIFIED_SWEEP = (
    "/v1/contracts/public/10000002/ sent no Last-Modified, so its pages cannot be "
    "matched to one generation; a refresh during the sweep could go unnoticed."
)


async def test_pages_without_last_modified_still_sweep_with_a_warning(caplog):
    """If CCP dropped the header, failing every sweep would stop ingestion outright. One
    line per sweep says the strongest check is gone."""
    result = await _sweep([
        (page, _contract_page([10 + page], 3, last_modified=None)) for page in (1, 2, 3)
    ])

    assert result == ([11, 12, 13], [])
    assert _loud_messages(caplog) == [UNVERIFIED_SWEEP]


async def test_later_pages_that_name_two_generations_restart_a_sweep_whose_first_named_none(caplog):
    """The header missing from page 1 is no reason to ignore it on the pages that have it."""
    result = await _sweep([
        (1, _contract_page([11], 3, last_modified=None)),
        (2, _contract_page([12], 3, last_modified=GENERATION_1)),
        (3, _contract_page([13], 3, last_modified=GENERATION_2)),
        *_whole_sweep(21, GENERATION_2),
    ])

    assert result == ([21, 22], [])
    assert _loud_messages(caplog) == [
        UNVERIFIED_SWEEP,
        "Sweep 1/3 of /v1/contracts/public/10000002/ was inconsistent: Page 3 of "
        "/v1/contracts/public/10000002/ is from another generation than the pages before it",
    ]


async def test_a_header_missing_from_page_1_alone_does_not_fail_the_region():
    result = await _sweep([
        (1, _contract_page([11], 3, last_modified=None)),
        (2, _contract_page([12], 3)),
        (3, _contract_page([13], 3)),
    ])

    assert result == ([11, 12, 13], [])


@pytest.mark.parametrize(
    "lifetime",
    [
        pytest.param({"fresh_for": None}, id="no-expiry-at-all"),
        pytest.param({"fresh_for": 40}, id="expires-while-the-sweep-runs"),
        pytest.param(
            {"Cache-Control": "public, max-age=100", "Age": "60"},
            id="partly-spent-in-a-shared-cache",
        ),
    ],
)
async def test_without_last_modified_a_lifetime_never_fails_a_healthy_region(lifetime):
    """Comparing the pages' Dates with page 1's expiry would call each of these a refresh on
    every attempt: the lifetime is shorter than the sweep, or a cache sent the original Date
    with an Age already taken off. Ingestion would then stop for good."""
    result = await _sweep([
        (page, _contract_page(
            [10 + page], 3, last_modified=None,
            answered_at=ESI_NOW + timedelta(seconds=25 * (page - 1)), **lifetime,
        ))
        for page in (1, 2, 3)
    ])

    assert result == ([11, 12, 13], [])


async def test_a_lifetime_that_never_moves_on_is_waited_out_only_once():
    first = (1, _contract_page([11], 2, last_modified=None, **{"Cache-Control": "max-age=0"}))

    result = await _sweep([first, first, (2, _contract_page([12], 2, last_modified=None))])

    assert result == ([11, 12], [2])


# --- deadlines: no call outlasts the time its owner gave it ------------------
# httpx limits each read, not the whole response, so a server that keeps trickling bytes
# holds an attempt open for as long as it likes. And a wait ESI asks for can be longer
# than the caller has left. Only `Deadline` reads the hand-moved clock in these tests.

ESI_SLEEP = "fastapi_app.core.esi_client_class.asyncio.sleep"


async def _never_answers(request: httpx.Request) -> httpx.Response:
    await asyncio.Event().wait()


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "respond, wait, attempts_counted",
    [
        (lambda request: httpx.Response(429, headers={"Retry-After": "50"}), 50, "rate_limited"),
        (lambda request: httpx.Response(420), 0.5, "rate_limited"),
        (lambda request: httpx.Response(503), 0.5, "server_error"),
        (_refuse_connection, 0.5, "network_error"),
    ],
    ids=["retry-after", "rate-limit-backoff", "server-error-backoff", "network-error-backoff"],
)
@pytest.mark.parametrize("seconds_short", [0, 0.1, 30])
async def test_a_wait_that_cannot_end_before_the_deadline_is_not_started(
    monkeypatch, respond, wait, attempts_counted, seconds_short
):
    """Sleeping first and failing afterwards would spend the caller's time for nothing."""
    Clock(monkeypatch)
    before = _request_counts()
    sleep = AsyncMock()
    deadline = Deadline.after(max(wait - seconds_short, 0.01))

    async with _client_over(respond, deadline=deadline) as client:
        with patch(ESI_SLEEP, new=sleep), pytest.raises(ESIDeadlineExceededError):
            await client.get_contract_items(ITEM_CONTRACT_ID)

    sleep.assert_not_awaited()
    assert _counted_since(before) == {("contract_items", attempts_counted): 1}


async def test_a_wait_the_deadline_has_room_for_is_slept_in_full(monkeypatch):
    clock = Clock(monkeypatch)
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        clock.advance(seconds)

    responses = [
        httpx.Response(429, headers={"Retry-After": "50"}),
        httpx.Response(200, json=[ITEM_ROWS[0]], headers={"X-Pages": "1"}),
    ]
    async with _client_over(
        lambda request: responses.pop(0), deadline=Deadline.after(51)
    ) as client:
        with patch(ESI_SLEEP, new=sleep):
            assert await client.get_contract_items(ITEM_CONTRACT_ID) == [ITEM_ROWS[0]]

    assert slept == [50]


async def test_a_sweep_does_not_wait_for_an_expiry_past_its_deadline(monkeypatch):
    """Holding a sweep until its list is replaced is a wait like any other, and running
    out of time is not an inconsistency: starting again would meet the same deadline."""
    Clock(monkeypatch)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.params["page"])
        return _contract_page([1], 2, fresh_for=10)

    sleep = AsyncMock()
    async with _client_over(respond, deadline=Deadline.after(12)) as client:
        with patch(ESI_SLEEP, new=sleep), pytest.raises(ESIDeadlineExceededError):
            await client.get_public_contracts(SWEEP_REGION)

    sleep.assert_not_awaited()
    assert requests == ["1"]


async def test_every_attempt_of_a_sweep_and_its_waits_share_one_deadline(monkeypatch):
    """Each attempt waits 12 s for an expiry and reads three pages of 5 s, and each is torn.
    Restarts must not renew the allowance: a rate-limited region could otherwise hold the
    run for hours, past the next one and past the lock."""
    clock = Clock(monkeypatch)
    pages, waits = [], []

    def respond(request: httpx.Request) -> httpx.Response:
        clock.advance(5)
        page = int(request.url.params["page"])
        pages.append(page)
        return _contract_page(
            [page], 2, fresh_for=10, last_modified=GENERATION_1 if page == 1 else GENERATION_2
        )

    async def sleep(seconds):
        waits.append(seconds)
        clock.advance(seconds)

    async with _client_over(respond, deadline=Deadline.after(60)) as client:
        with patch(ESI_SLEEP, new=sleep), pytest.raises(ESIDeadlineExceededError):
            await client.get_public_contracts(SWEEP_REGION)

    assert pages == [1, 1, 2] * 2 + [1]
    assert waits == [12, 12]


async def test_a_response_that_never_finishes_is_cut_off_and_retried(monkeypatch, caplog):
    monkeypatch.setattr("fastapi_app.core.esi_client_class.ESI_ATTEMPT_TIMEOUT_SECONDS", 0.01)
    before = _request_counts()
    attempts = []

    async def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) == 1:
            return await _never_answers(request)
        return httpx.Response(200, json=[ITEM_ROWS[0]], headers={"X-Pages": "1"})

    async with _client_over(respond) as client:
        with patch(ESI_SLEEP, new=AsyncMock()):
            assert await client.get_contract_items(ITEM_CONTRACT_ID) == [ITEM_ROWS[0]]

    assert _counted_since(before) == {
        ("contract_items", "network_error"): 1,
        ("contract_items", "ok"): 1,
    }
    assert _loud_messages(caplog) == [
        f"Network error for /v1/contracts/public/items/{ITEM_CONTRACT_ID}/?page=1 on attempt "
        "1/3: No complete response within 0.01s"
    ]


@pytest.mark.parametrize(
    "call, route",
    [
        (lambda client: client.get_contract_items(ITEM_CONTRACT_ID), "contract_items"),
        (lambda client: client.resolve_names(["Rifter"]), "universe_resolve"),
    ],
    ids=["items", "names-to-ids"],
)
async def test_an_attempt_is_cut_off_at_the_deadline_and_not_retried(call, route, caplog):
    before = _request_counts()

    async with _client_over(_never_answers, deadline=Deadline.after(0.02)) as client:
        with patch(ESI_SLEEP, new=AsyncMock()), pytest.raises(ESIDeadlineExceededError):
            await call(client)

    assert _counted_since(before) == {(route, "network_error"): 1}
    assert _loud_messages(caplog) == []


async def test_the_attempt_limit_is_a_minute_or_the_time_left_if_that_is_less(monkeypatch):
    Clock(monkeypatch)
    limits = []
    real_timeout = asyncio.timeout

    def recording_timeout(seconds):
        limits.append(seconds)
        return real_timeout(seconds)

    monkeypatch.setattr(
        "fastapi_app.core.esi_client_class.asyncio.timeout", recording_timeout
    )
    async with _client_over(lambda request: httpx.Response(204)) as client:
        for deadline in (None, Deadline.after(61), Deadline.after(59)):
            client.deadline = deadline
            await client.get_contract_items(ITEM_CONTRACT_ID)

    assert limits == [60, 60, 59]


@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.get_public_contracts(SWEEP_REGION),
        lambda client: client.get_contract_items(ITEM_CONTRACT_ID),
        lambda client: client.get_universe_type(587),
        lambda client: client.resolve_names(["Rifter"]),
    ],
    ids=["region", "items", "type", "names-to-ids"],
)
async def test_no_attempt_starts_after_the_deadline(monkeypatch, call):
    clock = Clock(monkeypatch)
    before = _request_counts()
    requests = []

    async with _client_over(requests.append, deadline=Deadline.after(5)) as client:
        clock.advance(5)
        with pytest.raises(ESIDeadlineExceededError):
            await call(client)

    assert requests == []
    assert _counted_since(before) == {}


async def test_name_resolution_stops_at_the_deadline_with_the_names_it_has(monkeypatch, caplog):
    """Names are kept from earlier runs, so a missing one costs little. The chunks left
    over must not each log an error for a request nobody made."""
    clock = Clock(monkeypatch)

    def respond(request: httpx.Request) -> httpx.Response:
        clock.advance(6)
        return httpx.Response(
            200, json=[{"id": i, "name": f"Name {i}"} for i in json.loads(request.content)]
        )

    async with _client_over(respond, deadline=Deadline.after(10)) as client:
        names = await client.resolve_ids_to_names(list(range(1, 4501)))

    assert names == {i: f"Name {i}" for i in range(1, 2001)}
    assert _loud_messages(caplog) == [
        "Name resolution stopped with 2500 of 4500 ids left: ESI request failed with "
        "status 0: No time left to request /v3/universe/names/"
    ]


async def test_cancelling_an_attempt_is_not_mistaken_for_a_timeout():
    """A shutdown cancels the run mid-request. Reading that as a slow response would
    retry it, and the run would outlive the shutdown."""
    before = _request_counts()
    started = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        started.set()
        return await _never_answers(request)

    async with _client_over(respond, deadline=Deadline.after(30)) as client:
        call = asyncio.create_task(client.get_contract_items(ITEM_CONTRACT_ID))
        await started.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    assert _counted_since(before) == {}


# --- the shared error budget -------------------------------------------------
# The governor says how long to wait, and the client does the waiting. A wait the caller
# has no patience or no time for must cost neither: no sleep and no request.


def _limit_headers(remain: int, reset: int) -> dict[str, str]:
    return {"X-Esi-Error-Limit-Remain": str(remain), "X-Esi-Error-Limit-Reset": str(reset)}


def _one_item_page(**headers: str) -> httpx.Response:
    return httpx.Response(200, json=[ITEM_ROWS[0]], headers={"X-Pages": "1", **headers})


def _governor_waited() -> dict[str, float]:
    return {
        lane: metric_value("hangar_bay_esi_governor_wait_seconds_total", lane=lane)
        for lane in label_values("hangar_bay_esi_governor_wait_seconds_total", "lane")
    }


class _GovernedTime:
    """One governor and a clock that sleeping moves, for clients that share them."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.governor = EsiGovernor(lambda: clock.now)
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(seconds)

    def every_lane_fails(self, remain: int, reset: int) -> None:
        """One error in each lane, which puts them all under the floors of the budget."""
        for lane in Lane:
            self.governor.observe(lane, "contract_items", 404, _limit_headers(remain, reset))


@pytest.fixture
def governed(monkeypatch):
    time = _GovernedTime(Clock(monkeypatch))
    monkeypatch.setattr(ESI_SLEEP, time.sleep)
    return time


async def test_every_lane_has_a_wait_series_from_startup():
    """increase() cannot see the first jump of a series that appears holding a value."""
    assert set(_governor_waited()) == {"interactive", "discovery", "enrichment", "market"}


async def test_a_client_waits_for_the_window_to_end_before_its_next_request(governed, caplog):
    """The figure one failed response carries holds back the request after it."""
    caplog.set_level(logging.INFO, logger="fastapi_app.core.esi_client_class")
    sent_at = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent_at.append(governed.clock.now)
        if len(sent_at) == 1:
            return httpx.Response(404, headers=_limit_headers(20, 20))
        return _one_item_page()

    waited = _governor_waited()
    async with _client_over(respond, governor=governed.governor) as client:
        with pytest.raises(ESIRequestFailedError):
            await client.get_contract_items(ITEM_CONTRACT_ID)
        governed.clock.advance(5)
        await client.get_contract_items(ITEM_CONTRACT_ID)

    assert sent_at == [1000, 1020]
    assert governed.slept == [15]
    assert _governor_waited() == waited | {"enrichment": waited["enrichment"] + 15}
    client_log = [r for r in caplog.records if r.name == "fastapi_app.core.esi_client_class"]
    assert [(r.levelname, r.getMessage()) for r in client_log] == [
        ("INFO", "Holding enrichment requests to ESI for 15s, to stay within its rate limits.")
    ]


async def test_our_own_errors_stop_enrichment_even_when_esi_reports_nothing(governed):
    """The twenty-first request waits until a minute has passed since the first error."""
    sent_at = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent_at.append(governed.clock.now)
        governed.clock.advance(1)
        return httpx.Response(404)

    async with _client_over(respond, governor=governed.governor) as client:
        for _ in range(21):
            with pytest.raises(ESIRequestFailedError):
                await client.get_contract_items(ITEM_CONTRACT_ID)

    # The first response arrived one second after its request was sent.
    assert sent_at == [*range(1000, 1020), 1061]
    assert governed.slept == [41]


async def test_errors_of_user_requests_do_not_stop_enrichment(governed):
    async with _client_over(
        lambda request: httpx.Response(404), governor=governed.governor, caller="request"
    ) as client:
        for _ in range(60):
            with pytest.raises(httpx.HTTPStatusError):
                await client.get_universe_type(587)

    assert governed.governor.wait_needed(Lane.ENRICHMENT, "universe_static") == 0


async def test_a_sweep_is_not_held_for_errors_of_others(governed):
    """Our address is shared. Were each page held for the next minute, a region's 32 pages
    would outlast the run, though none of them costs any of the budget."""
    pages = 32

    def respond(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        return _contract_page([page], pages, **_limit_headers(0, 60))

    async with _client_over(
        respond, governor=governed.governor, deadline=Deadline.after(2700)
    ) as client:
        contracts = await client.get_public_contracts(SWEEP_REGION)

    assert contracts == [{"contract_id": page} for page in range(1, pages + 1)]
    assert governed.slept == []


async def test_requests_that_get_no_response_cost_no_budget(governed):
    """ESI cannot have counted what it never answered."""
    async with _client_over(_refuse_connection, governor=governed.governor) as client:
        for _ in range(20):
            with pytest.raises(ESIRequestFailedError):
                await client.get_contract_items(ITEM_CONTRACT_ID)

    assert governed.slept == [0.5, 1.0] * 20


async def test_discovery_goes_on_while_enrichment_is_held(governed):
    governed.every_lane_fails(remain=20, reset=20)

    async with _client_over(
        lambda request: _contract_page([1], 1), governor=governed.governor
    ) as client:
        assert await client.get_public_contracts(SWEEP_REGION) == [{"contract_id": 1}]

    assert governed.slept == []


@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.get_universe_type(587),
        lambda client: client.resolve_names(["Tristan"]),
    ],
    ids=["get", "post"],
)
async def test_a_request_client_fails_fast_when_the_budget_is_spent(governed, call):
    """A user is told at once, instead of waiting out ingestion's errors."""
    governed.every_lane_fails(remain=5, reset=20)
    requests = []

    async with _client_over(
        requests.append, governor=governed.governor, caller="request", rate_limit_wait_budget=1.0
    ) as client:
        with pytest.raises(ESIBudgetExhaustedError) as excinfo:
            await call(client)

    assert excinfo.value.status_code == 420
    assert (requests, governed.slept) == ([], [])


async def test_a_user_is_served_from_the_budget_ingestion_may_not_touch(governed):
    governed.every_lane_fails(remain=6, reset=20)

    async with _client_over(
        lambda request: httpx.Response(200, json=TYPE_PAYLOAD),
        governor=governed.governor, caller="request", rate_limit_wait_budget=1.0,
    ) as client:
        assert await client.get_universe_type(587) == TYPE_PAYLOAD

    assert governed.slept == []


async def test_a_refused_request_client_does_not_ask_again(governed):
    """After a 420 every further attempt in the window is refused too, and counts as an error."""
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(420, headers=_limit_headers(0, 20))

    async with _client_over(
        respond, governor=governed.governor, caller="request", rate_limit_wait_budget=1.0
    ) as client:
        with pytest.raises(ESIBudgetExhaustedError):
            await client.get_universe_type(587)

    assert (len(requests), governed.slept) == (1, [])


@pytest.mark.parametrize(
    "refusal, slept",
    [
        (httpx.Response(420, headers={"X-Esi-Error-Limit-Reset": "33"}), [33]),
        (httpx.Response(420), [60]),
        (httpx.Response(429, headers={"Retry-After": "12"}), [12]),
        (httpx.Response(429), [0.5]),
    ],
    ids=["420", "420-without-reset", "429", "429-without-retry-after"],
)
async def test_a_refusal_is_waited_out_once(governed, refusal, slept):
    """The governor's wait stands in for the client's own backoff, not in addition to it.
    Where the refusal gives the governor nothing to go on, the backoff still applies."""
    responses = [refusal, _one_item_page()]

    async with _client_over(
        lambda request: responses.pop(0), governor=governed.governor
    ) as client:
        assert await client.get_contract_items(ITEM_CONTRACT_ID) == [ITEM_ROWS[0]]

    assert governed.slept == slept


async def test_waits_are_bounded_when_the_budget_never_recovers(governed, monkeypatch):
    """Waiting is no use if other users of our address spend each window as it opens."""
    sleep = StandingStill()
    monkeypatch.setattr(ESI_SLEEP, sleep)
    governed.every_lane_fails(remain=0, reset=20)
    requests = []

    async with _client_over(requests.append, governor=governed.governor) as client:
        with pytest.raises(ESIBudgetExhaustedError):
            await client.get_contract_items(ITEM_CONTRACT_ID)

    assert (requests, sleep.slept) == ([], [20, 20, 20])


async def test_the_third_wait_may_be_the_one_that_helps(governed, monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            governed.clock.advance(seconds)

    monkeypatch.setattr(ESI_SLEEP, sleep)
    governed.every_lane_fails(remain=0, reset=20)

    async with _client_over(
        lambda request: _one_item_page(), governor=governed.governor
    ) as client:
        assert await client.get_contract_items(ITEM_CONTRACT_ID) == [ITEM_ROWS[0]]

    assert slept == [20, 20, 20]


@pytest.mark.parametrize("seconds_left", [20, 5])
async def test_a_governor_wait_is_clipped_by_the_run_deadline(governed, seconds_left):
    governed.every_lane_fails(remain=0, reset=20)
    waited = _governor_waited()
    requests = []

    async with _client_over(
        requests.append, governor=governed.governor, deadline=Deadline.after(seconds_left)
    ) as client:
        with pytest.raises(ESIDeadlineExceededError):
            await client.get_contract_items(ITEM_CONTRACT_ID)

    assert (requests, governed.slept) == ([], [])
    assert _governor_waited() == waited


async def test_a_deadline_passed_while_waiting_stops_the_request(governed, monkeypatch):
    """The wait fitted when it began. Waking late must not let the request go out anyway."""

    async def oversleep(seconds):
        governed.clock.advance(seconds + 5)

    monkeypatch.setattr(ESI_SLEEP, oversleep)
    governed.every_lane_fails(remain=0, reset=20)
    requests = []

    async with _client_over(
        requests.append, governor=governed.governor, deadline=Deadline.after(22)
    ) as client:
        with pytest.raises(ESIDeadlineExceededError):
            await client.get_contract_items(ITEM_CONTRACT_ID)

    assert requests == []


async def test_a_cached_object_needs_no_budget(governed):
    governed.governor.observe(Lane.ENRICHMENT, "contract_items", 420, {})
    async with _client_over(
        lambda request: httpx.Response(500), governor=governed.governor
    ) as client:
        client.redis_client.get = AsyncMock(return_value=json.dumps(TYPE_PAYLOAD).encode())
        assert await client.get_universe_type(587) == TYPE_PAYLOAD

    assert governed.slept == []


# --- market orders and average prices ----------------------------------------
# The order book is several times the size of the whole cache, so nothing here may be
# stored in it: that would evict user sessions (pitfall DEPLOY-3).

ORDERS_BODY = (
    '[{"order_id": 7460618240, "type_id": 587, "location_id": 60003760,'
    ' "is_buy_order": false, "price": 1234567890123.45, "volume_remain": 5}]'
)


def _json_body(body: str, **headers: str) -> httpx.Response:
    return httpx.Response(200, content=body, headers=headers)


async def test_an_orders_page_asks_for_sell_orders_and_reports_the_page_total():
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return _json_body(ORDERS_BODY, **{"X-Pages": "293"})

    async with _client_over(respond) as client:
        orders, total_pages = await client.get_region_orders_page(10000002, 7)
        assert client.redis_client.ops == []

    assert requests == [
        "https://esi.evetech.net/v1/markets/10000002/orders/?order_type=sell&page=7"
    ]
    assert total_pages == 293
    assert [order["order_id"] for order in orders] == [7460618240]


async def test_order_prices_keep_every_digit_esi_sent():
    """0.1 and 1234567890123.45 have no exact binary form, so a float would alter them."""
    async with _client_over(lambda r: _json_body(ORDERS_BODY, **{"X-Pages": "1"})) as client:
        orders, _ = await client.get_region_orders_page(10000002, 1)

    assert isinstance(orders[0]["price"], Decimal)
    assert orders[0]["price"] == Decimal("1234567890123.45")


@pytest.mark.parametrize(
    "response, status",
    [
        pytest.param(httpx.Response(404, json={"error": "gone"}), 404, id="past-the-end"),
        pytest.param(httpx.Response(200, json=[]), 200, id="no-page-total"),
        pytest.param(_json_body("{}", **{"X-Pages": "1"}), 200, id="not-a-list"),
        pytest.param(_json_body("[", **{"X-Pages": "1"}), 200, id="not-json"),
    ],
)
async def test_an_unusable_orders_page_raises(response, status):
    async with _client_over(lambda request: response) as client:
        with pytest.raises(ESIRequestFailedError) as excinfo:
            await client.get_region_orders_page(10000002, 2)
    assert excinfo.value.status_code == status


async def test_market_prices_are_the_averages_by_type():
    """ESI leaves average_price out for a type it has none for. That is not a price of 0."""
    requests = []
    body = (
        '[{"type_id": 587, "adjusted_price": 1.5, "average_price": 450000.1},'
        ' {"type_id": 34, "average_price": 5},'
        ' {"type_id": 999, "adjusted_price": 2.0}]'
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return _json_body(body)

    async with _client_over(respond) as client:
        prices = await client.get_market_prices()
        assert client.redis_client.ops == []

    assert requests == ["https://esi.evetech.net/v1/markets/prices/"]
    assert prices == {587: Decimal("450000.1"), 34: Decimal("5")}
    assert all(isinstance(price, Decimal) for price in prices.values())


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(404, json={"error": "gone"}), id="client-error"),
        pytest.param(_json_body("{}"), id="not-a-list"),
        pytest.param(_json_body("["), id="not-json"),
    ],
)
async def test_unusable_market_prices_raise(response):
    async with _client_over(lambda request: response) as client:
        with pytest.raises(ESIRequestFailedError):
            await client.get_market_prices()
