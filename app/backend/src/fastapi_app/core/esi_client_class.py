import asyncio
import json
import logging
import math
import re
from contextlib import contextmanager
from functools import partial
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Mapping, Optional
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime

import httpx
import redis.asyncio as aioredis

from .deadline import Deadline
from .esi_governor import EsiGovernor, lane_for
from .exceptions import (
    ESIBudgetExhaustedError,
    ESIDeadlineExceededError,
    ESIRequestFailedError,
    ESISweepInconsistentError,
    ESIWorkStoppedError,
)
from .config import Settings
from .metrics import esi_governor_wait_seconds_total, esi_requests_total

logger = logging.getLogger(__name__)

# ESI's error-limit (420) and per-group token-bucket (429) responses mean "come back
# later", not "this request failed" — see _get_with_transient_retry.
RATE_LIMIT_STATUSES = frozenset({420, 429})

# ESI's error-limit window is 60s; nothing legitimate asks a caller to wait longer.
RATE_LIMIT_SLEEP_CEILING = 60.0

# The most one attempt may take from sending the request to reading the last byte. httpx's
# own limits apply to each read, so a response arriving in a trickle never meets them.
ESI_ATTEMPT_TIMEOUT_SECONDS = 60.0

# Once ESI has kept one fetch waiting this long, over all its pages and attempts, a deadline
# that cuts it off has shown it to be too slow. More than any healthy answer takes, and less
# than an enrichment run keeps back for type lookups (ITEM_FETCH_RESERVE_SECONDS).
SLOW_FETCH_SECONDS = 45.0

# How many times one request may be held back by the governor. The budget it waits for can be
# spent again by others while it sleeps, so without a limit it might never be sent.
MAX_GOVERNOR_WAITS = 3

# TTL for a page whose response describes no freshness lifetime we can read.
DEFAULT_CACHE_TTL_SECONDS = 600

# A region list is replaced as a whole when it expires, so a sweep that straddles the
# moment reads two different lists. A sweep about to is held until just after instead,
# and one that did anyway starts again, this many times in all.
SWEEP_MAX_ATTEMPTS = 3
SWEEP_EXPIRY_GUARD_SECONDS = 30.0
SWEEP_EXPIRY_SETTLE_SECONDS = 2.0

# Metric labels for the routes this client calls. First match wins: the item route sits
# beneath the region route.
_ESI_ROUTES = (
    ("contract_items", re.compile(r"^(?:/v\d+)?/contracts/public/items/")),
    ("region_contracts", re.compile(r"^(?:/v\d+)?/contracts/public/")),
    ("universe_static", re.compile(r"^(?:/v\d+)?/universe/(?:types|groups|categories)/")),
    ("universe_stations", re.compile(r"^(?:/v\d+)?/universe/stations/")),
    ("universe_resolve", re.compile(r"^(?:/v\d+)?/universe/(?:names|ids)/")),
    ("market_orders", re.compile(r"^(?:/v\d+)?/markets/\d+/orders/")),
    ("market_prices", re.compile(r"^(?:/v\d+)?/markets/prices/")),
)


def esi_route_label(path: str) -> str:
    """The metric label for a request path.

    Never derived from the path itself: paths carry ids, and a label holding one would
    create a time series per contract.
    """
    for label, pattern in _ESI_ROUTES:
        if pattern.match(path):
            return label
    return "other"


def esi_outcome_label(status: int) -> str:
    """The metric label for a response status."""
    if status == 304:
        return "not_modified"
    if status in RATE_LIMIT_STATUSES:
        return "rate_limited"
    if 200 <= status < 300:
        return "ok"
    if status >= 500:
        return "server_error"
    return "client_error"


def _parse_cache_control(header: Optional[str]) -> Dict[str, Optional[str]]:
    """Split a Cache-Control header into lower-cased directives.

    A directive with no `=value` maps to None, which is how `no-store` and a
    valueless `max-age` are told apart from `max-age=0`.
    """
    directives: Dict[str, Optional[str]] = {}
    if not header:
        return directives
    for part in header.split(","):
        name, sep, value = part.strip().partition("=")
        if name:
            directives[name.strip().lower()] = value.strip() if sep else None
    return directives


def _freshness_from_cache_control(
    directives: Dict[str, Optional[str]], age_header: Optional[str]
) -> Optional[int]:
    """Remaining freshness in seconds from Cache-Control, or None if it says nothing.

    None means "this header carries no lifetime" — an absent or invalid `max-age`
    (unparseable, valueless, or negative, none of which are valid delta-seconds) —
    and the caller falls back to Expires. A returned 0 is a real answer meaning
    "not fresh", not a missing one.

    `no-store` forbids storage outright. `no-cache` does not: it requires
    revalidation before reuse, and the ETag cache serves a stored body only on a
    304 — the origin confirming it is still current — so a stored entry satisfies
    it. Region sweeps store nothing and read only the lifetime from here.

    Age is subtracted because max-age is the response's total lifetime, not its
    remaining one: a shared upstream cache can hand us a response most of the way
    through it (RFC 9111 §4.2). An unparseable Age is ignored rather than assumed.
    """
    if "no-store" in directives:
        return 0
    raw_max_age = directives.get("max-age")
    if raw_max_age is None:
        return None
    try:
        max_age = int(raw_max_age)
    except ValueError:
        return None
    if max_age < 0:
        return None
    try:
        age = int(age_header) if age_header is not None else 0
    except ValueError:
        age = 0
    return max(max_age - max(age, 0), 0)


def _parse_http_date(value: Optional[str]) -> Optional[datetime]:
    """An HTTP date header as an aware datetime, or None when absent or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _remaining_freshness_seconds(headers: Mapping[str, str]) -> Optional[float]:
    """Seconds until this response's content expires, or None if it does not say.

    Cache-Control wins where it states a lifetime (pitfall ESI-2: `Expires` is being
    retired route by route). Otherwise it is Expires less Date, both read off ESI's
    clock, so an error in ours cannot shift it. Negative when already elapsed.
    """
    directives = _parse_cache_control(headers.get("Cache-Control"))
    freshness = _freshness_from_cache_control(directives, headers.get("Age"))
    if freshness is not None:
        return float(freshness)
    expires = _parse_http_date(headers.get("Expires"))
    answered = _parse_http_date(headers.get("Date"))
    if expires is None or answered is None:
        return None
    return (expires - answered).total_seconds()


def _expiry_wait_seconds(headers: Mapping[str, str]) -> Optional[float]:
    """How long to hold a sweep so that it starts just after the list is replaced.

    None when the expiry is comfortably far off, already past, or not stated.
    """
    remaining = _remaining_freshness_seconds(headers)
    if remaining is None or not 0 <= remaining <= SWEEP_EXPIRY_GUARD_SECONDS:
        return None
    return remaining + SWEEP_EXPIRY_SETTLE_SECONDS


def _rate_limit_wait(retry_after: Optional[str], attempt: int, backoff_factor: float) -> float:
    """Seconds to wait before retrying a 420/429.

    Retry-After drives the wait when it parses to a sane number; otherwise this falls
    back to the same exponential backoff schedule as a 5xx. The result is always
    finite, positive, and clamped to RATE_LIMIT_SLEEP_CEILING — an absent, garbled,
    negative, or non-finite header must not translate into an unbounded sleep
    (float("inf") parses, and asyncio.sleep honors it: an unclamped value can wedge
    the singleton ingestion job until restart). Note 420 (error limit) does not carry
    Retry-After at all — it always takes the fallback schedule here. EsiGovernor reads
    X-Esi-Error-Limit-Reset instead, and a client that has one waits by that.
    """
    try:
        wait = float(retry_after)
    except (TypeError, ValueError):
        wait = backoff_factor * (2 ** attempt)
    if not math.isfinite(wait) or wait <= 0:
        wait = backoff_factor * (2 ** attempt)
    return min(wait, RATE_LIMIT_SLEEP_CEILING)


class _AnswerTime:
    """How long ESI has kept one fetch waiting. Pauses of the client's own do not count."""

    def __init__(self, deadline: Optional[Deadline]):
        self.seconds = 0.0
        self._deadline = deadline

    async def of(self, send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
        """Issue one attempt and count the time it takes, also if it is cut off."""
        if self._deadline is None:
            return await send()
        time_left = self._deadline.remaining()
        try:
            return await send()
        finally:
            self.seconds += time_left - self._deadline.remaining()


class ESIClient:
    """
    An asynchronous client for interacting with the EVE Online ESI API.

    This client can operate in two modes:
    1.  As a dependency-injected service with shared `httpx` and `redis` clients
        for high-performance API request handling.
    2.  As a picklable, standalone context manager for background jobs (e.g.,
        APScheduler), where it creates and manages its own clients on-demand.
    """

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        redis_client: Optional[aioredis.Redis] = None,
        rate_limit_wait_budget: float = RATE_LIMIT_SLEEP_CEILING,
        caller: str = "ingestion",
        deadline: Optional[Deadline] = None,
        governor: Optional[EsiGovernor] = None,
    ):
        self.settings = settings
        self._http_client = http_client
        self._redis_client = redis_client
        self._managed_http_client: Optional[httpx.AsyncClient] = None
        self._managed_redis_client: Optional[aioredis.Redis] = None
        # A computed rate-limit wait beyond this budget is not slept at all — the
        # caller fails fast instead. This bounds each individual wait, not the request
        # total: under a 1.0s budget a 420's fallback schedule sleeps 0.5s (attempt 1)
        # and 1.0s (attempt 2, exactly at the strict > threshold), so a user request
        # can still spend ~1.5s per ESI call retrying before it gives up.
        # Background ingestion (its own managed clients, no override) keeps the full 60s
        # patience; the request-scoped dependency overrides this down to fail user
        # requests fast (core/dependencies.py). It limits each of the governor's waits
        # in the same way.
        self.rate_limit_wait_budget = rate_limit_wait_budget
        # Who this client's requests are counted for: "ingestion" or "request".
        self.caller = caller
        # When every call this client makes must be over, retries and waits included. One
        # allowance shared by them all, not one each. None sets no limit beyond the
        # attempt's own. A client that outlives one piece of work has it reassigned by the
        # job that owns it, which is safe only because no other work uses that client.
        self.deadline = deadline
        # What ESI's rate limits allow, shared with every other client in the process.
        # None holds nothing back.
        self.governor = governor

    @property
    def http_client(self) -> httpx.AsyncClient:
        """Returns the active HTTP client, raising an error if unavailable."""
        client = self._http_client or self._managed_http_client
        if not client:
            raise RuntimeError(
                "HTTP client is not available. ESIClient must be used as a context "
                "manager if clients are not injected at instantiation."
            )
        return client

    @property
    def redis_client(self) -> aioredis.Redis:
        """Returns the active Redis client, raising an error if unavailable."""
        client = self._redis_client or self._managed_redis_client
        if not client:
            raise RuntimeError(
                "Redis client is not available. ESIClient must be used as a context "
                "manager if clients are not injected at instantiation."
            )
        return client

    @staticmethod
    def default_headers(settings) -> Dict[str, str]:
        """The headers every ESI request carries.

        X-Compatibility-Date is not optional in practice. A request without it is served
        the OLDEST published date rather than the newest, so omitting it pins the whole
        application to a contract chosen by CCP rather than by us — one CCP can raise with
        notice, changing response shapes with no commit on our side (pitfall ESI-4).
        """
        return {
            "User-Agent": settings.ESI_USER_AGENT,
            "X-Compatibility-Date": settings.ESI_COMPATIBILITY_DATE,
        }

    async def __aenter__(self):
        """Initializes clients if they were not provided during instantiation."""
        if not self._http_client:
            self._managed_http_client = httpx.AsyncClient(
                base_url=self.settings.ESI_BASE_URL,
                headers=self.default_headers(self.settings),
                timeout=self.settings.ESI_TIMEOUT,
            )
        if not self._redis_client:
            self._managed_redis_client = aioredis.from_url(
                str(self.settings.CACHE_URL)
            )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Closes clients that were created by the context manager."""
        if self._managed_http_client:
            await self._managed_http_client.aclose()
        if self._managed_redis_client:
            await self._managed_redis_client.aclose()

    async def get_esi_data_with_etag_caching(
        self, path: str, all_pages: bool = False, ignore_404: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Generic method to fetch data from ESI, with ETag caching, pagination, and retries.
        This method uses the shared httpx and redis clients.
        """
        full_data = []
        page = 1

        while True:
            paginated_path = f"{path}?page={page}"
            etag_key = f"etag:{paginated_path}"
            data_key = f"data:{paginated_path}"

            cached_etag = await self.redis_client.get(etag_key)
            if isinstance(cached_etag, bytes):
                cached_etag = cached_etag.decode()
            headers = {"If-None-Match": cached_etag or ""}

            response = await self._get_with_transient_retry(paginated_path, headers=headers)

            if response.status_code == 404 and ignore_404:
                logger.debug(f"Received 404 for {paginated_path}, treating as end of pages.")
                break
            if response.status_code == 204:
                logger.debug(f"Received 204 for {paginated_path}, treating as end of pages.")
                break

            if response.status_code == 304:
                logger.debug(f"ETag cache hit for {paginated_path}. Serving data from cache.")
                page_data = await self._read_etag_cached_page(data_key)
                full_data.extend(page_data)
            else:
                response.raise_for_status()
                # ESI can return 200 OK with an empty body, which is not valid JSON.
                # Check for content before attempting to parse.
                if not response.content:
                    page_data = []
                else:
                    page_data = response.json()

                if page_data:
                    full_data.extend(page_data)
                    await self._store_page_cache(etag_key, data_key, response)

            if self._last_page_reached(response, page, page_data, all_pages):
                break

            page += 1

        return full_data

    async def _read_etag_cached_page(self, data_key: str) -> list:
        """Read a page body previously stored alongside its ETag.

        An absent entry yields an empty page: a 304 whose cached body was evicted
        does not fall back to a live fetch.
        """
        cached_data = await self.redis_client.get(data_key)
        if not cached_data:
            return []
        return json.loads(cached_data)

    def _cache_ttl_seconds(self, response: httpx.Response) -> int:
        """Seconds to cache a page for, read from Cache-Control, else Expires.

        Cache-Control wins where it states a lifetime, per RFC 9111 and ESI's own
        guidance: routes converting to event-driven invalidation keep emitting
        Expires for back-compat only, where it no longer describes when the cache
        turns over (CCP dev blog, 2026-01-27 — see pitfall ESI-2). Routes that have
        not converted send a bare `Cache-Control: public` with no lifetime at all,
        so Expires stays in charge there and their TTLs are unchanged.

        Zero means "do not store". An absent, already-elapsed, or unparseable
        Expires with nothing better available yields DEFAULT_CACHE_TTL_SECONDS.

        An over-long TTL costs freshness nothing: entries are never served blind,
        only revalidated by a conditional request, so a stale one yields a 200 with
        the new body. Too short merely forfeits a 304.
        """
        directives = _parse_cache_control(response.headers.get("Cache-Control"))
        freshness = _freshness_from_cache_control(directives, response.headers.get("Age"))
        if freshness is not None:
            return freshness

        expires_header = response.headers.get("Expires")
        cache_duration_seconds = DEFAULT_CACHE_TTL_SECONDS
        if expires_header:
            try:
                expire_time = parsedate_to_datetime(expires_header).replace(tzinfo=timezone.utc)
                current_time = datetime.now(timezone.utc)
                if expire_time > current_time:
                    cache_duration_seconds = int((expire_time - current_time).total_seconds())
            except Exception:
                pass
        return cache_duration_seconds

    async def _store_page_cache(
        self, etag_key: str, data_key: str, response: httpx.Response
    ) -> None:
        """Store a page's ETag and raw body under a shared TTL.

        A response carrying no ETag is not cached at all — without a validator the
        stored body could never be revalidated by a later conditional request.
        Neither is one whose headers give it no remaining freshness (`no-store`, or
        a max-age already spent): a zero TTL is Valkey's "no expiry" sentinel, so
        writing it would strand the entry forever rather than skip it.
        """
        new_etag = response.headers.get("ETag")
        if not new_etag:
            return
        cache_duration_seconds = self._cache_ttl_seconds(response)
        if cache_duration_seconds <= 0:
            return
        await self.redis_client.set(etag_key, new_etag, ex=cache_duration_seconds)
        await self.redis_client.set(data_key, response.content, ex=cache_duration_seconds)

    def _last_page_reached(
        self, response: httpx.Response, page: int, page_data: list, all_pages: bool
    ) -> bool:
        """Whether the pagination walk ends after this page.

        Order is load-bearing: single-page mode and an empty page each terminate
        before X-Pages is read, so an unparseable header on those responses never
        reaches int() and stays inert.
        """
        if not all_pages:
            return True
        if not page_data:
            return True
        total_pages_header = response.headers.get("X-Pages")
        return bool(total_pages_header and page >= int(total_pages_header))

    async def get_public_contracts(self, region_id: int) -> list[dict[str, Any]]:
        """Fetches every public contract of a region as of one moment, or raises.

        Never returns part of the list. Ingestion takes a contract missing from it as
        delisted and hides it, so a truncated list, or one pieced together from before
        and after a refresh, would take live contracts off the site. When this raises,
        the region's contracts stay as they were.
        """
        path = f"/v1/contracts/public/{region_id}/"
        attempt = 1
        while True:
            try:
                return await self._sweep_region(path)
            except ESISweepInconsistentError as error:
                if attempt == SWEEP_MAX_ATTEMPTS:
                    raise
                logger.warning(
                    "Sweep %s/%s of %s was inconsistent: %s",
                    attempt, SWEEP_MAX_ATTEMPTS, path, error.message,
                )
            attempt += 1

    async def _sweep_region(self, path: str) -> list[dict[str, Any]]:
        """Read every page of a region list once, raising if they do not fit together."""
        first_page = f"{path}?page=1"
        response = await self._get_with_transient_retry(first_page)
        contracts, total_pages = self._read_page(response, "region")
        wait = _expiry_wait_seconds(response.headers)
        if total_pages > 1 and wait is not None:
            # Once only: a lifetime that never moves on must not stall ingestion.
            await self._sleep(wait)
            response = await self._get_with_transient_retry(first_page)
            contracts, total_pages = self._read_page(response, "region")
        if not contracts and total_pages > 1:
            raise ESISweepInconsistentError(200, f"Page 1 of {path} is empty")

        generation = response.headers.get("Last-Modified")
        if total_pages > 1 and generation is None:
            logger.warning(
                "%s sent no Last-Modified, so its pages cannot be matched to one "
                "generation; a refresh during the sweep could go unnoticed.",
                path,
            )
        for page in range(2, total_pages + 1):
            page_contracts, page_generation = await self._get_later_sweep_page(
                path, page, total_pages
            )
            # The first page to name a generation speaks for all that follow it.
            generation = generation or page_generation
            if page_generation != generation:
                raise ESISweepInconsistentError(
                    200, f"Page {page} of {path} is from another generation than the "
                    "pages before it",
                )
            contracts.extend(page_contracts)
        # A repeat means a page was served twice or the list moved between requests, so
        # some other contract is missing even though every header agreed.
        if len({contract["contract_id"] for contract in contracts}) != len(contracts):
            raise ESISweepInconsistentError(200, f"Repeated contracts in {path}")
        return contracts

    async def _get_later_sweep_page(
        self, path: str, page: int, total_pages: int
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        """One page after the first and the generation it names, None when it names none.

        Raises ESISweepInconsistentError if page 1's page total does not hold for it.
        """
        response = await self._get_with_transient_retry(f"{path}?page={page}")
        # Page 1 promised this page, so its absence means the list has changed since.
        if response.status_code in (204, 304, 404):
            raise ESISweepInconsistentError(
                response.status_code, f"Page {page} of {path} is missing"
            )
        contracts, page_total = self._read_page(response, "region")
        if not contracts:
            raise ESISweepInconsistentError(200, f"Page {page} of {path} is empty")
        if page_total != total_pages:
            raise ESISweepInconsistentError(
                200, f"Page {page} of {path} advertises {page_total} pages, page 1 {total_pages}"
            )
        return contracts, response.headers.get("Last-Modified")

    async def get_contract_items(self, contract_id: int) -> list[dict[str, Any]]:
        """Fetches every item of a public contract, or raises.

        Never returns a prefix of the advertised pages. Ingestion stamps a contract
        COMPLETED from this result and stops revisiting it, so a truncated list would
        be permanent, and could clear a ship flag whose ship sits on a missing page.

        Reads no cache and sends no conditional headers: a completed contract is not
        asked for again, so a stored page would only add a way to lose one (a 304
        whose cached body was evicted).

        A 204 on page 1 means the contract expired or was just accepted and yields [].
        After page 1 it means the contract went away mid-walk, which is a failure.
        """
        path = f"/v1/contracts/public/items/{contract_id}/"
        with self._one_fetch(path) as answer_time:
            return await self._walk_item_pages(path, answer_time)

    async def _walk_item_pages(
        self, path: str, answer_time: _AnswerTime
    ) -> list[dict[str, Any]]:
        """Read every page of an item list, or raise."""
        items: list[dict[str, Any]] = []
        total_pages = None
        page = 1
        while True:
            page_path = f"{path}?page={page}"
            response = await self._get_with_transient_retry(
                page_path, answer_time=answer_time
            )
            if response.status_code == 204 and page == 1:
                return []
            page_items, response_pages = self._read_page(response, "item")
            if total_pages is not None and response_pages != total_pages:
                raise ESIRequestFailedError(200, f"Inconsistent X-Pages for {page_path}")
            total_pages = response_pages
            if not page_items and (page != 1 or total_pages != 1):
                raise ESIRequestFailedError(200, f"Empty item page for {page_path}")
            items.extend(page_items)
            if page == total_pages:
                break
            page += 1
        # A repeated record means a page was served twice or the pages shifted between
        # requests, so some other item is missing even though the page count matched.
        if len({item.get("record_id") for item in items}) != len(items):
            raise ESIRequestFailedError(200, f"Repeated item records for {path}")
        return items

    async def get_region_sell_orders_page(
        self, region_id: int, page: int
    ) -> tuple[list[dict[str, Any]], int]:
        """One page of a region's sell orders and the page total it advertises, or raises.

        Prices are Decimals. Nothing is cached: a region's whole book is larger than the
        Valkey instance, and storing it would evict user sessions (pitfall DEPLOY-3).

        ESI replaces the book every five minutes, sooner than a caller can read all of it,
        so pages can come from different versions. The total can change with them.
        """
        response = await self._get_with_transient_retry(
            f"/v1/markets/{region_id}/orders/?order_type=sell&page={page}"
        )
        return self._read_page(response, "market order", parse_float=Decimal)

    async def get_market_prices(self) -> list[dict[str, Any]]:
        """ESI's average and adjusted price of every type, as Decimals, or raises.

        Uncached for the same reason as the order pages. Either price can be absent.
        """
        response = await self._get_with_transient_retry("/v1/markets/prices/")
        return self._read_rows(response, "market price", parse_float=Decimal)

    def _read_page(
        self, response: httpx.Response, kind: str, **json_options: Any
    ) -> tuple[list[dict[str, Any]], int]:
        """One page's rows and the page total it advertises. `kind` names it in errors.

        ESI does not document X-Pages as required, so failing without it is this
        client's own policy: completeness cannot be established any other way.
        """
        payload = self._read_rows(response, kind, **json_options)
        path = response.request.url.raw_path.decode("ascii")
        try:
            total_pages = int(response.headers.get("X-Pages"))
        except (TypeError, ValueError) as exc:
            raise ESIRequestFailedError(200, f"Invalid X-Pages for {path}") from exc
        if total_pages < 1:
            raise ESIRequestFailedError(200, f"Invalid X-Pages for {path}")
        return payload, total_pages

    def _read_rows(
        self, response: httpx.Response, kind: str, **json_options: Any
    ) -> list[dict[str, Any]]:
        """The rows of a response that must be a 200 holding a list of objects."""
        path = response.request.url.raw_path.decode("ascii")
        if response.status_code != 200:
            raise ESIRequestFailedError(
                response.status_code, f"Unexpected {kind} response for {path}"
            )
        try:
            payload = response.json(**json_options)
        except ValueError as exc:
            raise ESIRequestFailedError(200, f"Invalid {kind} JSON for {path}") from exc
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ESIRequestFailedError(200, f"Invalid {kind} array for {path}")
        return payload

    @contextmanager
    def _one_fetch(self, path: str) -> Iterator[_AnswerTime]:
        """Time one fetch, and let a deadline that cuts it off mean failure if ESI was slow.

        Being stopped says nothing about what was asked for, so a caller asks for it again,
        and first. Something ESI is always too slow with would then use up every run.
        """
        answer_time = _AnswerTime(self.deadline)
        try:
            yield answer_time
        except ESIDeadlineExceededError as error:
            if answer_time.seconds < SLOW_FETCH_SECONDS:
                raise
            raise ESIRequestFailedError(
                message=f"ESI took over {answer_time.seconds:.0f}s to answer {path}"
            ) from error

    async def _wait_out_rate_limit_or_give_up(
        self, path: str, response: httpx.Response, attempt: int, max_retries: int, backoff_factor: float
    ) -> tuple[httpx.HTTPStatusError, bool]:
        """Log a 420/429, then either sleep out its (clamped) wait or give up on it.

        Returns (exception_to_record, gave_up). gave_up is True when the computed wait
        exceeds this client's rate_limit_wait_budget — the caller must stop retrying now,
        failing fast rather than holding the connection through ESI's cool-down, instead
        of sleeping. Otherwise this sleeps (skipped on the final attempt) and the caller
        retries as usual. Where the governor holds the next attempt back, that wait
        replaces this one.
        """
        exc = httpx.HTTPStatusError(
            f"Rate limited '{response.status_code}'", request=response.request, response=response,
        )
        retry_after = response.headers.get("Retry-After")
        logger.warning(
            f"ESI rate limited {path} with {response.status_code}; "
            f"Retry-After={retry_after!r}. Attempt {attempt + 1}/{max_retries}."
        )
        wait = _rate_limit_wait(retry_after, attempt, backoff_factor)
        if wait > self.rate_limit_wait_budget:
            return exc, True
        if attempt < max_retries - 1 and self._governor_wait_seconds(path) <= 0:
            await self._sleep(wait)
        return exc, False

    def _governor_wait_seconds(self, path: str) -> float:
        """How long ESI's rate limits hold a request to this path back, 0 if they do not."""
        if self.governor is None:
            return 0.0
        route = esi_route_label(path)
        return self.governor.wait_needed(lane_for(route, self.caller), route)

    async def _wait_for_governor(self, path: str) -> None:
        """Hold a request until ESI's rate limits allow it, or refuse to send it at all."""
        lane = lane_for(esi_route_label(path), self.caller)
        waits = 0
        while (wait := self._governor_wait_seconds(path)) > 0:
            if waits == MAX_GOVERNOR_WAITS or wait > self.rate_limit_wait_budget:
                raise ESIBudgetExhaustedError(
                    message=f"ESI's rate limits hold {path} back for another {wait:.0f}s"
                )
            logger.info(
                "Holding %s requests to ESI for %.0fs, to stay within its rate limits.", lane, wait
            )
            await self._sleep(wait)
            esi_governor_wait_seconds_total.labels(lane).inc(wait)
            waits += 1

    async def _sleep(self, seconds: float) -> None:
        """Wait, or raise at once when the deadline would arrive first."""
        if self.deadline is not None and seconds >= self.deadline.remaining():
            raise ESIDeadlineExceededError(
                message=f"A wait of {seconds:g}s would outlast the deadline"
            )
        await asyncio.sleep(seconds)

    async def _send(
        self, path: str, send: Callable[[], Awaitable[httpx.Response]]
    ) -> httpx.Response:
        """Issue one HTTP attempt within the time allowed for it, and count it.

        Its response or error is passed on untouched. An attempt cut off by its own limit
        raises httpx.ReadTimeout, like any other slow response. One cut off by the
        deadline, or not begun because none of it was left, raises
        ESIDeadlineExceededError, which no caller here retries. Nor is the
        ESIBudgetExhaustedError retried that means ESI's rate limits left no room for it.
        """
        await self._wait_for_governor(path)
        route = esi_route_label(path)
        time_left = math.inf if self.deadline is None else self.deadline.remaining()
        if time_left <= 0:
            raise ESIDeadlineExceededError(message=f"No time left to request {path}")
        try:
            async with asyncio.timeout(min(ESI_ATTEMPT_TIMEOUT_SECONDS, time_left)):
                response = await send()
        except httpx.RequestError:
            esi_requests_total.labels(route, self.caller, "network_error").inc()
            raise
        except TimeoutError as error:
            esi_requests_total.labels(route, self.caller, "network_error").inc()
            if time_left <= ESI_ATTEMPT_TIMEOUT_SECONDS:
                raise ESIDeadlineExceededError(
                    message=f"Request to {path} was cut off at the deadline"
                ) from error
            raise httpx.ReadTimeout(
                f"No complete response within {ESI_ATTEMPT_TIMEOUT_SECONDS:g}s"
            ) from error
        esi_requests_total.labels(
            route, self.caller, esi_outcome_label(response.status_code)
        ).inc()
        if self.governor is not None:
            self.governor.observe(
                lane_for(route, self.caller), route, response.status_code, response.headers
            )
        return response

    async def _get_with_transient_retry(
        self,
        path: str,
        headers: Optional[Dict[str, str]] = None,
        answer_time: Optional[_AnswerTime] = None,
    ) -> httpx.Response:
        """GET with bounded retry on transient failures (5xx + network errors).

        4xx responses return normally — callers decide what non-5xx statuses mean.
        Exhausted retries surface as ESIRequestFailedError (status carried when the
        failure was HTTP, absent for pure network errors).
        """
        max_retries = 3
        backoff_factor = 0.5  # seconds
        answer_time = answer_time or _AnswerTime(self.deadline)
        send = partial(answer_time.of, partial(self.http_client.get, path, headers=headers))
        response = None
        last_exception = None
        for attempt in range(max_retries):
            try:
                response = await self._send(path, send)
                # 420 (ESI error limit) and 429 (token bucket) mean "come back later", not
                # "this request failed". Treating them as ordinary 4xx burns error budget and
                # records the run as successful over missing data.
                if response.status_code in RATE_LIMIT_STATUSES:
                    last_exception, gave_up = await self._wait_out_rate_limit_or_give_up(
                        path, response, attempt, max_retries, backoff_factor
                    )
                    if gave_up:
                        # last_exception is already set; exhaustion handling below raises the
                        # identical ESIRequestFailedError a spent retry budget would.
                        break
                    continue
                if response.status_code < 500:
                    last_exception = None
                    break
                last_exception = httpx.HTTPStatusError(
                    f"Server error '{response.status_code}'", request=response.request, response=response
                )
                logger.warning(
                    f"ESI request to {path} failed with status {response.status_code}. "
                    f"Attempt {attempt + 1}/{max_retries}."
                )
            except (httpx.ReadTimeout, httpx.ConnectError) as e:
                last_exception = e
                logger.warning(f"Network error for {path} on attempt {attempt + 1}/{max_retries}: {e}")
            if attempt < max_retries - 1:
                await self._sleep(backoff_factor * (2 ** attempt))

        if last_exception is not None:
            if isinstance(last_exception, httpx.HTTPStatusError):
                raise ESIRequestFailedError(
                    status_code=last_exception.response.status_code, message=str(last_exception)
                )
            raise ESIRequestFailedError(message=f"Network error for {path}: {last_exception}")
        return response

    async def _get_esi_object(self, path: str, cache_seconds: int = 86_400) -> dict[str, Any]:
        """GET a single-OBJECT ESI endpoint with a plain Valkey TTL cache.

        The paginated ETag helper is list-shaped: `full_data.extend(page)`
        flattens a dict payload into its KEYS, silently destroying the data
        (found live when type resolution returned key lists). Object endpoints
        must come through here instead. These are static-data endpoints, so a
        long dumb TTL beats conditional requests.
        """
        cache_key = f"esi-object:{path}"
        try:
            cached = await self.redis_client.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception as e:
            logger.warning(f"Object cache read failed for {path}: {e}")

        # Transient failures (5xx + network) are retried so a blip on
        # /universe/types|groups doesn't silently un-enrich a run's ship contracts.
        # 4xx (e.g. 404) still falls straight through to raise_for_status below.
        with self._one_fetch(path) as answer_time:
            response = await self._get_with_transient_retry(path, answer_time=answer_time)

        response.raise_for_status()
        # A malformed 2xx body (e.g. an upstream HTML error page) must not escape as a raw
        # ValueError/500 — decoding failures normalize to ESIRequestFailedError (status 0),
        # which the caller maps to a retryable 502 alongside network/5xx outages (design §4.5).
        try:
            data = response.json()
        except ValueError:
            raise ESIRequestFailedError(message=f"Non-JSON body from {path}")
        if not isinstance(data, dict):
            raise ESIRequestFailedError(
                message=f"Expected JSON object from {path}, got {type(data).__name__}"
            )
        try:
            await self.redis_client.set(cache_key, response.content, ex=cache_seconds)
        except Exception as e:
            logger.warning(f"Object cache write failed for {path}: {e}")
        return data

    async def get_universe_type(self, type_id: int) -> dict[str, Any]:
        """Fetches static type info (name, group_id, market_group_id)."""
        return await self._get_esi_object(f"/v3/universe/types/{type_id}/")

    async def get_universe_group(self, group_id: int) -> dict[str, Any]:
        """Fetches static group info (name, category_id)."""
        return await self._get_esi_object(f"/v1/universe/groups/{group_id}/")

    async def get_universe_category(self, category_id: int) -> dict[str, Any]:
        """Fetches static dogma category info (name). Immutable set; long TTL."""
        return await self._get_esi_object(f"/v1/universe/categories/{category_id}/")

    async def get_universe_station(self, station_id: int) -> dict[str, Any]:
        """Fetches static NPC-station info (name, `system_id`, type_id).

        Public — no token, no scope. The player-structure counterpart
        (/universe/structures/) is not: it requires
        esi-universe.read_structures.v1 and 403s for structures the token's
        character cannot dock at, so it has no tokenless equivalent here. That
        route also names the field `solar_system_id`, not `system_id`.
        """
        return await self._get_esi_object(f"/v2/universe/stations/{station_id}/")

    async def resolve_ids_to_names(self, ids: list[int]) -> dict[int, str]:
        """Resolves a list of EVE Online IDs to their names."""
        if not ids:
            return {}

        resolved_names = {}
        unique_ids = sorted(list(set(ids)))
        chunk_size = 1000
        path = "/v3/universe/names/"

        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i:i + chunk_size]
            try:
                response = await self._send(
                    path, partial(self.http_client.post, path, json=chunk)
                )
                response.raise_for_status()
                for item in response.json():
                    resolved_names[item['id']] = item['name']
            except ESIWorkStoppedError as e:
                logger.warning(
                    "Name resolution stopped with %s of %s ids left: %s",
                    len(unique_ids) - i, len(unique_ids), e,
                )
                break
            except httpx.HTTPStatusError as e:
                logger.error(f"ESI ID resolution failed for chunk starting with {chunk[0]}: {e}")
                continue
            except Exception as e:
                logger.error(f"An unexpected error occurred during ID resolution: {e}")
                continue

        return resolved_names

    async def resolve_names(self, names: list[str]) -> dict[str, Any]:
        """Resolve exact EVE names to ids via POST /v1/universe/ids/ (version-pinned per ESI-1).

        Returns the parsed response body — a dict of category → [{id, name}, ...] (e.g.
        `inventory_types`); an unmatched name yields a 200 with that category absent. Unlike
        the enrichment fetches this is not cached: watchlist adds are rare and the caller wants
        an authoritative resolution. Non-2xx statuses and network errors surface as
        ESIRequestFailedError so the caller can map 4xx→400 / 5xx→502 (design §4.5).
        """
        path = "/v1/universe/ids/"
        try:
            response = await self._send(path, partial(self.http_client.post, path, json=names))
        except httpx.RequestError as e:
            # RequestError covers ReadTimeout / ConnectError / ConnectTimeout / etc. — any transport
            # failure surfaces as ESIRequestFailedError so the caller maps it to 502, never a raw 500.
            raise ESIRequestFailedError(message=f"Network error resolving names: {e}")
        if not (200 <= response.status_code < 300):
            raise ESIRequestFailedError(
                status_code=response.status_code,
                message=f"universe/ids resolution failed: HTTP {response.status_code}",
            )
        try:
            data = response.json()
        except ValueError:
            raise ESIRequestFailedError(message="Non-JSON body from /v1/universe/ids/")
        if not isinstance(data, dict):
            raise ESIRequestFailedError(
                message=f"Expected JSON object from /v1/universe/ids/, got {type(data).__name__}"
            )
        return data
