# ABOUTME: Checks the committed solar-system map against known New Eden distances and totals.
# ABOUTME: Skips while the generated map is absent, which the application treats as "jumps unknown".
"""The expected figures were not taken from the map being checked, except the link count, which
says so. The other totals and the Jita to Amarr pair come from a third-party export of the map
(docs/superpowers/specs/2026-08-10-reward-per-jump-spec.md, "the edge list, actually
fetched"); the 42 jumps to 1DQ1-A come from ESI's own router
(docs/superpowers/specs/2026-08-01-courier-route-jumps-spike.md); the 31 jumps to G-0Q86 come
from CCP's Static Data Export, searched by separate code (same reward-per-jump spec, "Zarzakh
is not a through-route").

ESI's router is no check on a pair whose shortest route could use Zarzakh, because it goes
through. The 42 above holds with or without that system.

If one fails, find out why before changing it. CCP does occasionally add stargates, but an
export that lost some looks exactly the same from here.
"""

import pytest

from fastapi_app.services.route_graph import (
    SOLAR_SYSTEMS_FILE,
    UNKNOWN_ROUTE,
    JumpCounts,
    load_solar_system_map,
)

pytestmark = pytest.mark.skipif(
    not SOLAR_SYSTEMS_FILE.exists(),
    reason=(
        "the solar-system map is not in this checkout: run "
        "`pdm run generate-solar-system-map` (see fastapi_app/data/README.md)"
    ),
)

JITA = 30000142
PERIMETER = 30000144
AMARR = 30002187
ONE_DQ1_A = 30004759
G_0Q86 = 30001041


@pytest.fixture(scope="module")
def committed_map():
    return load_solar_system_map(SOLAR_SYSTEMS_FILE)


@pytest.fixture(scope="module")
def neighbours() -> dict[int, set[int]]:
    """The stargate links, read here without the loader so the totals below are independent
    of it."""
    rows = SOLAR_SYSTEMS_FILE.read_text(encoding="utf-8").splitlines()[1:]
    linked = {}
    for row in rows:
        system, _, neighbour_ids = row.split("\t")
        linked[int(system)] = {int(neighbour) for neighbour in neighbour_ids.split()}
    return linked


def _component_sizes(neighbours: dict[int, set[int]]) -> list[int]:
    unvisited = {system for system, linked in neighbours.items() if linked}
    sizes = []
    while unvisited:
        pending = [unvisited.pop()]
        size = 0
        while pending:
            size += 1
            found = neighbours[pending.pop()] & unvisited
            unvisited -= found
            pending.extend(found)
        sizes.append(size)
    return sorted(sizes, reverse=True)


def test_jita_and_perimeter_are_neighbours(committed_map):
    assert committed_map.jump_counts(JITA, PERIMETER) == JumpCounts(1, 1)


def test_jita_to_amarr_is_eleven_jumps_or_thirty_four_in_high_sec(committed_map):
    """ESI's own `secure` route for this pair is 45 jumps. Finding the 34 is the reason the
    search exists."""
    assert committed_map.jump_counts(JITA, AMARR) == JumpCounts(
        shortest=11, high_sec_only=34
    )


def test_a_null_sec_destination_has_a_route_but_no_high_sec_one(committed_map):
    counts = committed_map.jump_counts(JITA, ONE_DQ1_A)
    assert counts.shortest == 42
    assert counts.high_sec_only is None


def test_a_route_that_zarzakh_would_shorten_goes_the_long_way(committed_map):
    """14 jumps by way of Zarzakh, which a hauler cannot cross; 31 around it."""
    assert committed_map.jump_counts(JITA, G_0Q86) == JumpCounts(31, None)


def test_no_system_sits_so_close_to_the_high_sec_cutoff_that_precision_decides_it():
    """The source rounds to six decimals, so a system this close could be on either side of
    the cutoff. If one exists, how to treat it is a decision to make, not a rounding accident
    to inherit."""
    rows = SOLAR_SYSTEMS_FILE.read_text(encoding="utf-8").splitlines()[1:]
    security = {int(row.split("\t")[0]): float(row.split("\t")[1]) for row in rows}
    assert {s: v for s, v in security.items() if abs(v - 0.45) < 1e-6} == {}


def test_every_system_is_present_with_or_without_stargates(neighbours):
    assert len(neighbours) == 8490


def test_the_number_of_stargate_links_has_not_changed_unnoticed(neighbours):
    """Counted in CCP's own stargate table, release 20261217T111834Z, so this cannot show that
    the table was complete then. It makes any later change in the links a deliberate one: losing
    a single link moves none of the other totals unless it cuts a system off. The third-party
    export of August 2026 had 6,989; which two links it lacked was not established."""
    assert sum(len(linked) for linked in neighbours.values()) == 2 * 6991


def test_the_connected_systems_and_their_components_are_all_present(neighbours):
    """New Eden, then Pochven, then two pockets no gate leads into."""
    assert sum(1 for linked in neighbours.values() if linked) == 5268
    assert _component_sizes(neighbours) == [5228, 27, 7, 6]


def test_the_smaller_components_cannot_be_reached_from_jita(committed_map, neighbours):
    reachable, frontier = {JITA}, [JITA]
    while frontier:
        found = neighbours[frontier.pop()] - reachable
        reachable |= found
        frontier.extend(found)
    isolated = {s for s, linked in neighbours.items() if linked} - reachable

    assert len(isolated) == 27 + 7 + 6
    assert {committed_map.jump_counts(JITA, system) for system in isolated} == {
        UNKNOWN_ROUTE
    }
