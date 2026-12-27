# ABOUTME: Decides how long an ESI request must wait so that errors never exhaust ESI's budget.
# ABOUTME: Keeps the limits ESI last reported, and reserves the end of the budget for what matters.
import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping
from enum import StrEnum

from .metrics import esi_error_budget_remaining, esi_governor_wait_seconds_total

logger = logging.getLogger(__name__)


class Lane(StrEnum):
    """What a request is for, which decides how early it must stop for the others."""

    INTERACTIVE = "interactive"
    DISCOVERY = "discovery"
    ENRICHMENT = "enrichment"
    MARKET = "market"


# Each lane's series exists from startup because increase() cannot see the first jump of
# one that appears already holding a value.
for _lane in Lane:
    esi_governor_wait_seconds_total.labels(_lane)


# A lane whose requests have caused an error in this window stops sending once ESI reports
# this many errors or fewer left. A lane without one is never held for the figure: our
# outbound address is shared, so others can spend the budget, and a request that succeeds
# costs none of it.
# Enrichment's floor covers its lookups in flight, at most 8 (ENRICHMENT_CONCURRENCY). The
# last of them may be sent with 21 left. If all 8 then fail, 21 - 8 = 13 remain, and
# discovery needs more than 10. A floor of 18 would do; 2 are spare for user requests that
# fail meanwhile. The first 8 lookups of a window are not covered, because none has failed
# yet when they are sent.
# Market prices are the least urgent, so they stop no later than enrichment does.
ERROR_BUDGET_FLOOR = {
    Lane.INTERACTIVE: 5, Lane.DISCOVERY: 10, Lane.ENRICHMENT: 20, Lane.MARKET: 20,
}

# Enrichment also stops once its own requests have caused this many errors in a window. With
# its lookups in flight it can reach 19 + 8 = 27. The other 73 are for user requests,
# discovery and whoever shares our address, who may need theirs later in the minute.
ENRICHMENT_ERROR_ALLOWANCE = 20

# ESI counts errors per minute, so no block it reports can last longer.
ERROR_WINDOW_SECONDS = 60.0

_ENRICHMENT_ROUTES = frozenset({"contract_items", "universe_static"})
_MARKET_ROUTES = frozenset({"market_orders", "market_prices"})

# Routes known to use ESI's other kind of rate limit. At 2 tokens a page, an hourly read of
# the order book uses about 600 of the 12,000 allowed every 15 minutes, so it needs no pacing.
_TOKEN_BUCKET_ROUTES = frozenset({"market_orders"})


def lane_for(route: str, caller: str) -> Lane:
    """The lane of a request, from its route label and the caller it is counted for."""
    if caller == "request":
        return Lane.INTERACTIVE
    if route in _ENRICHMENT_ROUTES:
        return Lane.ENRICHMENT
    if route in _MARKET_ROUTES:
        return Lane.MARKET
    return Lane.DISCOVERY


def _whole_number(value: object) -> int | None:
    """A header holding a plain count, or None for anything else.

    Only a string is read: a test double converts to a number without complaint.
    """
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    return int(value) if len(value) <= 9 else None


class EsiGovernor:
    """The state of ESI's rate limits, shared by every client in the process.

    It never sleeps and never raises. A client asks wait_needed before each request,
    waits as it sees fit, and passes every response to observe.

    ESI allows 100 errors a minute and then refuses every route with 420. How many are left
    is taken from its headers, because other clients share our outbound address. Without
    usable headers only a 420 and the count of enrichment's own errors hold anything back.

    The state lives in this process, which is correct only while one worker and one
    instance run (pitfall DEPLOY-2). A second process would need it in Valkey.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._remaining = 0
        self._window_ends = clock()
        self._own_errors: Counter[Lane] = Counter()
        self._own_errors_expire = clock()
        self._all_blocked_until = clock()
        self._route_blocked_until: dict[str, float] = {}
        self._token_bucket_routes = set(_TOKEN_BUCKET_ROUTES)

    def wait_needed(self, lane: Lane, route: str) -> float:
        """Seconds until this lane may send a request to this route; 0.0 means now."""
        now = self._clock()
        own_errors = self._own_errors[lane] if now < self._own_errors_expire else 0
        blocks = [self._all_blocked_until, self._route_blocked_until.get(route, 0.0)]
        if own_errors and self._remaining <= ERROR_BUDGET_FLOOR[lane]:
            blocks.append(self._window_ends)
        if lane is Lane.ENRICHMENT and own_errors >= ENRICHMENT_ERROR_ALLOWANCE:
            blocks.append(self._own_errors_expire)
        return max(0.0, max(blocks) - now)

    def observe(
        self, lane: Lane, route: str, status: int, headers: Mapping[str, str]
    ) -> None:
        """Take in what a response says about ESI's limits."""
        now = self._clock()
        remaining = _whole_number(headers.get("X-Esi-Error-Limit-Remain"))
        reset = _whole_number(headers.get("X-Esi-Error-Limit-Reset"))
        until_reset = (
            ERROR_WINDOW_SECONDS if reset is None else min(reset, ERROR_WINDOW_SECONDS)
        )
        if remaining is not None and reset is not None:
            self._note_error_budget(remaining, now + until_reset)
        # ESI counts every response that is neither 2xx nor 3xx.
        if status not in range(200, 400):
            if now >= self._own_errors_expire:
                self._own_errors.clear()
                self._own_errors_expire = now + until_reset
            self._own_errors[lane] += 1
        if status == 420:
            self._all_blocked_until = now + until_reset
        if status == 429:
            retry_after = _whole_number(headers.get("Retry-After"))
            if retry_after is not None:
                self._route_blocked_until[route] = now + min(
                    retry_after, ERROR_WINDOW_SECONDS
                )
        self._warn_of_token_bucket(route, headers)

    def _note_error_budget(self, remaining: int, window_ends: float) -> None:
        """Keep the lowest figure reported in one error window, and the earliest end.

        Responses in the same second can disagree, saying 98 and 100 (pitfall ESI-10).
        Each figure names its window by when it ends, in whole seconds. One ending half a
        window later or more belongs to the next. One ending as much earlier belongs to the
        window before, sent by a response that took long to arrive.

        A slow response makes its window seem to end later than it does, by as long as it
        took, and nothing makes it seem to end sooner. So the earliest end is the best one,
        and a lane is held too long only until a prompt response is seen.
        """
        if self._clock() < self._window_ends:
            later_by = window_ends - self._window_ends
            if later_by <= -ERROR_WINDOW_SECONDS / 2:
                return
            if later_by < ERROR_WINDOW_SECONDS / 2:
                remaining = min(remaining, self._remaining)
                window_ends = min(window_ends, self._window_ends)
        self._remaining = remaining
        self._window_ends = window_ends
        esi_error_budget_remaining.set(remaining)

    def _warn_of_token_bucket(self, route: str, headers: Mapping[str, str]) -> None:
        """Say once per route that ESI has moved it to its other kind of rate limit."""
        limit = headers.get("X-Ratelimit-Limit")
        if not isinstance(limit, str) or route in self._token_bucket_routes:
            return
        self._token_bucket_routes.add(route)
        logger.warning(
            "ESI now limits %s by token bucket: group %r, limit %r. "
            "Requests to it are not paced for that.",
            route,
            headers.get("X-Ratelimit-Group"),
            limit,
        )
