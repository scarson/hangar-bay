# ABOUTME: Tests for EsiGovernor, which decides how long an ESI request must wait for budget.
# ABOUTME: Covers the lanes, the error window, 420 and 429 blocks, and unusable headers.
import logging
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fastapi_app.core.esi_client_class import _ESI_ROUTES
from fastapi_app.core.esi_governor import EsiGovernor, Lane, lane_for
from fastapi_app.tests.metric_samples import metric_value

SOURCE_ROOT = Path(__file__).parents[3]
ROUTES = [label for label, _ in _ESI_ROUTES]


class _Seconds:
    """A clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Seconds:
    return _Seconds()


@pytest.fixture
def governor(clock: _Seconds) -> EsiGovernor:
    return EsiGovernor(clock)


def _budget(remain: object, reset: object) -> dict:
    return {"X-Esi-Error-Limit-Remain": remain, "X-Esi-Error-Limit-Reset": reset}


def _waits(governor: EsiGovernor, route: str = "contract_items") -> dict[str, float]:
    """The wait each lane is told, by lane name."""
    return {lane.value: governor.wait_needed(lane, route) for lane in Lane}


NO_WAITS = {"interactive": 0.0, "discovery": 0.0, "enrichment": 0.0, "prices": 0.0}


def _fail(
    governor: EsiGovernor,
    times: int,
    headers: dict,
    status: int = 404,
    lanes: Iterable[Lane] = (Lane.ENRICHMENT,),
) -> None:
    for lane in lanes:
        for _ in range(times):
            governor.observe(lane, "contract_items", status, headers)


@pytest.mark.parametrize(
    "route, caller, lane",
    [
        ("region_contracts", "ingestion", Lane.DISCOVERY),
        ("universe_resolve", "ingestion", Lane.DISCOVERY),
        ("universe_stations", "ingestion", Lane.DISCOVERY),
        ("other", "ingestion", Lane.DISCOVERY),
        ("contract_items", "ingestion", Lane.ENRICHMENT),
        ("universe_static", "ingestion", Lane.ENRICHMENT),
        ("market_orders", "ingestion", Lane.PRICES),
        ("market_prices", "ingestion", Lane.PRICES),
        ("universe_static", "request", Lane.INTERACTIVE),
        ("universe_resolve", "request", Lane.INTERACTIVE),
    ],
)
def test_each_request_belongs_to_one_lane(route, caller, lane):
    assert lane_for(route, caller) is lane


def test_absent_headers_never_block(governor: EsiGovernor):
    assert _waits(governor) == NO_WAITS
    governor.observe(Lane.ENRICHMENT, "contract_items", 200, {})
    governor.observe(Lane.ENRICHMENT, "contract_items", 503, {})
    assert _waits(governor) == NO_WAITS


@pytest.mark.parametrize(
    "unusable",
    [
        MagicMock(),
        None,
        3,
        "",
        " ",
        "nan",
        "inf",
        "-1",
        "abc",
        "1.5",
        "1_0",
        "9" * 5000,
    ],
)
def test_non_string_and_garbage_headers_are_ignored(governor: EsiGovernor, unusable):
    """A mock converts to the integer 1, which would read as a nearly spent budget."""
    governor.observe(Lane.ENRICHMENT, "contract_items", 404, _budget(unusable, "30"))
    governor.observe(Lane.ENRICHMENT, "contract_items", 404, _budget("0", unusable))
    governor.observe(Lane.ENRICHMENT, "contract_items", 429, {"Retry-After": unusable})
    assert _waits(governor) == NO_WAITS


def test_a_mock_response_never_blocks(governor: EsiGovernor):
    governor.observe(Lane.ENRICHMENT, "contract_items", MagicMock(), MagicMock())
    assert _waits(governor) == NO_WAITS


@pytest.mark.parametrize(
    "remain, held",
    [
        (100, []),
        (21, []),
        (20, ["prices", "enrichment"]),
        (11, ["prices", "enrichment"]),
        (10, ["prices", "enrichment", "discovery"]),
        (6, ["prices", "enrichment", "discovery"]),
        (5, ["prices", "enrichment", "discovery", "interactive"]),
        (0, ["prices", "enrichment", "discovery", "interactive"]),
    ],
)
def test_prices_and_enrichment_yield_before_discovery(governor: EsiGovernor, remain, held):
    """Of lanes that all have errors, each stops at its own floor, so what is left goes to
    the ones that matter more."""
    _fail(governor, 1, _budget(str(remain), "30"), lanes=Lane)
    assert _waits(governor) == NO_WAITS | dict.fromkeys(held, 30.0)
    assert _waits(governor, "region_contracts") == _waits(governor)


@pytest.mark.parametrize("remain", ["40", "0"])
def test_errors_of_others_leave_healthy_lanes_alone(governor: EsiGovernor, remain):
    """A request that succeeds costs no budget, so holding it back would protect nothing."""
    for lane in Lane:
        for _ in range(200):
            governor.observe(lane, "contract_items", 200, _budget(remain, "30"))
            assert _waits(governor) == NO_WAITS


def test_a_refused_price_request_does_not_hold_contracts_back(governor: EsiGovernor):
    """Prices can be an hour late. A contract sweep that waits for them could not be."""
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("5", "30"))
    governor.observe(Lane.PRICES, "market_orders", 429, {"Retry-After": "40"})
    assert governor.wait_needed(Lane.DISCOVERY, "region_contracts") == 0
    assert governor.wait_needed(Lane.ENRICHMENT, "contract_items") == 0
    assert governor.wait_needed(Lane.PRICES, "market_orders") == 40


def test_an_error_in_one_lane_does_not_set_when_the_errors_of_another_expire(
    governor: EsiGovernor, clock: _Seconds
):
    """The order route reports no error window, so a minute is assumed for its errors."""
    governor.observe(Lane.PRICES, "market_orders", 429, {})
    clock.now += 1
    _fail(governor, 20, _budget("60", "9"))
    assert governor.wait_needed(Lane.ENRICHMENT, "contract_items") == 9
    clock.now += 9
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("100", "60"))
    assert _waits(governor) == NO_WAITS


@pytest.mark.parametrize("lane", list(Lane))
def test_one_error_puts_only_its_own_lane_under_the_floor(governor: EsiGovernor, lane):
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("5", "30"))
    _fail(governor, 1, {}, lanes=[lane])
    assert _waits(governor) == NO_WAITS | {lane.value: 30.0}


def test_an_error_of_an_earlier_window_does_not_put_its_lane_under_the_floor(
    governor: EsiGovernor, clock: _Seconds
):
    _fail(governor, 1, _budget("50", "30"), lanes=Lane)
    clock.now += 30
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("0", "60"))
    assert _waits(governor) == NO_WAITS


@pytest.mark.parametrize(
    "first, later, seconds",
    [
        ({}, {}, 60),
        (_budget("45", "30"), _budget("45", "20"), 30),
        ({"X-Esi-Error-Limit-Reset": "soon"}, {}, 60),
    ],
)
def test_enrichment_stops_after_twenty_errors_of_its_own(
    governor: EsiGovernor, clock: _Seconds, first, later, seconds
):
    """Counted here, so it holds whether or not ESI reports a figure, and until the window
    ends: the reported one, or else a minute from the first error."""
    _fail(governor, 1, first)
    clock.now += 10
    _fail(governor, 18, later)
    assert _waits(governor) == NO_WAITS
    _fail(governor, 1, later)
    held = {"enrichment": float(seconds - 10)}
    assert _waits(governor) == NO_WAITS | held
    assert _waits(governor, "universe_static") == NO_WAITS | held


def test_the_count_of_our_own_errors_starts_again_with_the_window(
    governor: EsiGovernor, clock: _Seconds
):
    _fail(governor, 20, {})
    clock.now += 60
    assert _waits(governor) == NO_WAITS
    _fail(governor, 19, {})
    assert _waits(governor) == NO_WAITS
    _fail(governor, 1, {})
    assert _waits(governor) == NO_WAITS | {"enrichment": 60.0}


@pytest.mark.parametrize(
    "status, counts",
    [
        (200, False),
        (204, False),
        (304, False),
        (400, True),
        (403, True),
        (404, True),
        (429, True),
        (500, True),
        (503, True),
        (520, True),
    ],
)
def test_an_error_is_whatever_esi_counts_as_one(governor: EsiGovernor, status, counts):
    """CCP's rule is any response that is neither 2xx nor 3xx."""
    _fail(governor, 20, {}, status)
    assert (_waits(governor)["enrichment"] > 0) is counts


def test_errors_of_other_lanes_are_not_held_against_enrichment(governor: EsiGovernor):
    for lane in (Lane.DISCOVERY, Lane.INTERACTIVE):
        for _ in range(60):
            governor.observe(lane, "universe_static", 404, {})
    assert _waits(governor) == NO_WAITS


def test_the_budget_reopens_when_the_window_ends(
    governor: EsiGovernor, clock: _Seconds
):
    _fail(governor, 1, _budget("0", "30"), lanes=Lane)
    clock.now += 29
    assert _waits(governor) == dict.fromkeys(NO_WAITS, 1.0)
    clock.now += 1
    assert _waits(governor) == NO_WAITS


def test_the_lowest_figure_of_a_window_is_the_one_kept(
    governor: EsiGovernor, clock: _Seconds
):
    """Responses disagree about what is left, so one can still report 100 when another has
    said that ESI is about to refuse. Both figures belong to one window, though the seconds they
    give for its end differ slightly."""
    _fail(governor, 1, _budget("15", "30"), lanes=Lane)
    clock.now += 0.4
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("100", "30"))
    assert governor.wait_needed(Lane.ENRICHMENT, "contract_items") > 0
    governor.observe(Lane.ENRICHMENT, "contract_items", 404, _budget("4", "30"))
    assert governor.wait_needed(Lane.INTERACTIVE, "contract_items") > 0


@pytest.mark.parametrize(
    "later_reset, held",
    [("60", False), ("59", True), ("30", True), ("1", True)],
)
def test_a_figure_ending_half_a_window_later_opens_the_next_window(
    governor: EsiGovernor, clock: _Seconds, later_reset, held
):
    """Our estimate of a window's end can be late, so a response from the next one can arrive
    before it. Its figure must replace the old one, not be compared with it."""
    _fail(governor, 1, {}, lanes=Lane)
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("0", "31"))
    clock.now += 1
    governor.observe(
        Lane.DISCOVERY, "region_contracts", 200, _budget("100", later_reset)
    )
    assert all(_waits(governor).values()) is held


def test_a_late_response_cannot_end_a_window_early(
    governor: EsiGovernor, clock: _Seconds
):
    """A response sent just before the minute turned can arrive after one sent since."""
    _fail(governor, 1, _budget("4", "59"), lanes=Lane)
    clock.now += 1
    for reset in ("2", "28"):
        governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("90", reset))
        assert _waits(governor) == dict.fromkeys(NO_WAITS, 58.0)


@pytest.mark.parametrize("arrival", ["slow-first", "slow-last"])
def test_a_slow_response_does_not_prolong_its_window(
    governor: EsiGovernor, clock: _Seconds, arrival
):
    """Reset is counted from when a response arrives, so one that took 18 s makes its minute
    seem to end 18 s later than a prompt one does."""
    _fail(governor, 1, {}, lanes=Lane)
    prompt, slow = _budget("4", "20"), _budget("4", "38")
    for headers in (slow, prompt) if arrival == "slow-first" else (prompt, slow):
        governor.observe(Lane.DISCOVERY, "region_contracts", 200, headers)
    clock.now += 1
    assert _waits(governor) == dict.fromkeys(NO_WAITS, 19.0)


@pytest.mark.parametrize("late_reset, held", [("30", False), ("31", True)])
def test_a_figure_of_the_window_before_is_not_held_against_this_one(
    governor: EsiGovernor, late_reset, held
):
    """The minute that is over may have been spent when this one has hardly been touched."""
    _fail(governor, 1, {}, lanes=Lane)
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("100", "60"))
    governor.observe(Lane.DISCOVERY, "region_contracts", 200, _budget("0", late_reset))
    assert _waits(governor) == dict.fromkeys(NO_WAITS, 31.0 if held else 0.0)


def test_the_first_figure_is_taken_as_it_is(governor: EsiGovernor):
    """However little of its window is left, nothing earlier exists to compare it with."""
    _fail(governor, 1, _budget("100", "5"), lanes=Lane)
    assert _waits(governor) == NO_WAITS


def test_a_window_is_never_believed_to_be_longer_than_a_minute(governor: EsiGovernor):
    _fail(governor, 1, _budget("0", "99999"), lanes=Lane)
    assert _waits(governor) == dict.fromkeys(NO_WAITS, 60.0)


@pytest.mark.parametrize(
    "headers, seconds",
    [
        (_budget("0", "17"), 17),
        ({"X-Esi-Error-Limit-Reset": "17"}, 17),
        ({}, 60),
        (_budget("0", "soon"), 60),
        (_budget("0", "99999"), 60),
    ],
)
def test_420_blocks_every_route_until_reset(
    governor: EsiGovernor, clock: _Seconds, headers, seconds
):
    governor.observe(Lane.ENRICHMENT, "contract_items", 420, headers)
    for route in ROUTES:
        assert _waits(governor, route) == dict.fromkeys(NO_WAITS, float(seconds))
    clock.now += seconds
    for route in ROUTES:
        assert _waits(governor, route) == NO_WAITS


def test_a_response_sent_before_a_420_does_not_lift_it(governor: EsiGovernor):
    """Lookups run several at a time, so one that succeeded can arrive after the refusal."""
    governor.observe(Lane.ENRICHMENT, "contract_items", 420, {})
    governor.observe(Lane.ENRICHMENT, "universe_static", 200, _budget("90", "20"))
    assert _waits(governor) == dict.fromkeys(NO_WAITS, 60.0)


@pytest.mark.parametrize("retry_after, seconds", [("12", 12), ("99999", 60)])
def test_429_blocks_only_its_own_route(
    governor: EsiGovernor, clock: _Seconds, retry_after, seconds
):
    governor.observe(
        Lane.ENRICHMENT, "contract_items", 429, {"Retry-After": retry_after}
    )
    assert _waits(governor, "contract_items") == dict.fromkeys(NO_WAITS, float(seconds))
    assert _waits(governor, "region_contracts") == NO_WAITS
    clock.now += seconds
    assert _waits(governor, "contract_items") == NO_WAITS


def test_retry_after_means_nothing_on_other_responses(governor: EsiGovernor):
    governor.observe(Lane.ENRICHMENT, "contract_items", 503, {"Retry-After": "12"})
    assert _waits(governor) == NO_WAITS


def test_the_longest_of_several_waits_applies(governor: EsiGovernor):
    governor.observe(
        Lane.ENRICHMENT,
        "contract_items",
        429,
        {"Retry-After": "12", **_budget("0", "40")},
    )
    _fail(governor, 1, {}, lanes=[Lane.DISCOVERY])
    assert governor.wait_needed(Lane.DISCOVERY, "contract_items") == 40
    governor.observe(Lane.ENRICHMENT, "contract_items", 429, {"Retry-After": "55"})
    assert governor.wait_needed(Lane.DISCOVERY, "contract_items") == 55
    assert governor.wait_needed(Lane.DISCOVERY, "region_contracts") == 40


def test_the_remaining_budget_is_published(governor: EsiGovernor, clock: _Seconds):
    name = "hangar_bay_esi_error_budget_remaining"
    governor.observe(Lane.ENRICHMENT, "contract_items", 200, _budget("88", "30"))
    assert metric_value(name) == 88
    governor.observe(Lane.ENRICHMENT, "contract_items", 200, _budget("100", "30"))
    governor.observe(Lane.ENRICHMENT, "contract_items", 200, {})
    assert metric_value(name) == 88
    clock.now += 30
    governor.observe(Lane.ENRICHMENT, "contract_items", 200, _budget("100", "60"))
    assert metric_value(name) == 100


def test_a_new_process_does_not_report_a_spent_budget():
    """A gauge starts at 0, which here would read as no budget left at all. Asked of a fresh
    interpreter, because the registry of this one has already been written to."""
    script = (
        "from prometheus_client import REGISTRY; import fastapi_app.core.metrics; "
        "print(REGISTRY.get_sample_value('hangar_bay_esi_error_budget_remaining'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=SOURCE_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "nan"


def test_the_first_token_bucket_header_is_logged_once(governor: EsiGovernor, caplog):
    headers = {"X-Ratelimit-Group": "contract", "X-Ratelimit-Limit": "600/15m"}
    with caplog.at_level(logging.INFO):
        governor.observe(Lane.ENRICHMENT, "contract_items", 200, headers)
        governor.observe(Lane.ENRICHMENT, "contract_items", 200, headers)
        governor.observe(
            Lane.DISCOVERY, "region_contracts", 200, {"X-Ratelimit-Limit": "15/15m"}
        )
        governor.observe(Lane.ENRICHMENT, "universe_static", 200, _budget("100", "30"))
        governor.observe(Lane.ENRICHMENT, "universe_static", 200, MagicMock())
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        (
            "WARNING",
            "ESI now limits contract_items by token bucket: group 'contract', limit '600/15m'. "
            "Requests to it are not paced for that.",
        ),
        (
            "WARNING",
            "ESI now limits region_contracts by token bucket: group None, limit '15/15m'. "
            "Requests to it are not paced for that.",
        ),
    ]
