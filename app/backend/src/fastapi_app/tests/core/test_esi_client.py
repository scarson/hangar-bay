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

The request-counting section at the end uses the same controlled transport and reads
the counter back from the Prometheus registry.
"""

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from fastapi_app.core.config import Settings
from fastapi_app.core.esi_client_class import (
    RATE_LIMIT_SLEEP_CEILING,
    ESIClient,
    _rate_limit_wait,
    esi_outcome_label,
    esi_route_label,
)
from fastapi_app.core.exceptions import ESIRequestFailedError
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
    "contract_items", "region_contracts", "universe_static", "universe_resolve", "other",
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
        (lambda c: c.get_esi_data_with_etag_caching(f"/v1/killmails/{ID_IN_PATH}/"), "other"),
    ],
)
async def test_route_label_never_contains_an_id(call, route):
    """A label holding an id would mint one time series per contract, for ever. Every
    fetch the client offers must therefore land on a fixed label."""

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/v1/contracts/") or path.startswith("/v1/killmails/"):
            return httpx.Response(200, json=[ITEM_ROWS[0]], headers={"X-Pages": "1"})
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
