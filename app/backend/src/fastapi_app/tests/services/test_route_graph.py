# ABOUTME: Tests the solar-system map loader and jump-count search on small hand-built maps.
# ABOUTME: The real map's known distances are checked in test_solar_system_map_acceptance.py.
import hashlib
import json
import logging

import pytest

from fastapi_app.services import route_graph
from fastapi_app.services.route_graph import (
    UNKNOWN_ROUTE,
    JumpCounts,
    SolarSystemMap,
    is_high_sec,
    load_solar_system_map,
)

# The map every search test reads. ORIGIN and DESTINATION have two routes between them: two
# jumps through a low-sec system, or four that stay in high-sec.
#
#   ORIGIN ── LOW_SEC_GAP ── DESTINATION        LOW_SEC_GAP ── NULL_SEC
#      └── DETOUR_1 ── DETOUR_2 ── DETOUR_3 ──┘
#
#   POCHVEN_A ── POCHVEN_B  (gates, but none to anywhere above)
#   GATELESS                (no gates at all, like a wormhole system)
ORIGIN, LOW_SEC_GAP, DESTINATION, NULL_SEC = 1, 2, 3, 4
DETOUR_1, DETOUR_2, DETOUR_3 = 11, 12, 13
POCHVEN_A, POCHVEN_B, GATELESS = 21, 22, 31
NOT_ON_THE_MAP = 999

SECURITY = {
    ORIGIN: 0.9,
    LOW_SEC_GAP: 0.421,
    DESTINATION: 1.0,
    NULL_SEC: -0.3,
    DETOUR_1: 0.5,
    DETOUR_2: 0.45,
    DETOUR_3: 0.7,
    POCHVEN_A: -1.0,
    POCHVEN_B: -1.0,
    GATELESS: -0.99,
}
LINKS = [
    (ORIGIN, LOW_SEC_GAP),
    (LOW_SEC_GAP, DESTINATION),
    (LOW_SEC_GAP, NULL_SEC),
    (ORIGIN, DETOUR_1),
    (DETOUR_1, DETOUR_2),
    (DETOUR_2, DETOUR_3),
    (DETOUR_3, DESTINATION),
    (POCHVEN_A, POCHVEN_B),
]


def _small_map() -> SolarSystemMap:
    neighbours = {system: set() for system in SECURITY}
    for one, other in LINKS:
        neighbours[one].add(other)
        neighbours[other].add(one)
    return SolarSystemMap(SECURITY, neighbours)


# --- The two counts ---


def test_a_high_sec_route_longer_than_the_shortest_reports_both_counts():
    assert _small_map().jump_counts(ORIGIN, DESTINATION) == JumpCounts(
        shortest=2, high_sec_only=4
    )


def test_neighbouring_high_sec_systems_are_one_jump_either_way():
    assert _small_map().jump_counts(ORIGIN, DETOUR_1) == JumpCounts(1, 1)


@pytest.mark.parametrize(
    "origin, destination, shortest",
    [(ORIGIN, NULL_SEC, 2), (NULL_SEC, ORIGIN, 2), (LOW_SEC_GAP, NULL_SEC, 1)],
)
def test_a_route_with_an_end_outside_high_sec_has_no_high_sec_count(
    origin, destination, shortest
):
    """ESI's `secure` answers this case with a long route that still crosses low-sec.
    The honest answer is that no high-sec route exists."""
    assert _small_map().jump_counts(origin, destination) == JumpCounts(shortest, None)


def test_systems_in_separate_components_have_no_route():
    """Not vacuous: both systems are on the map and both have gates."""
    small_map = _small_map()
    assert small_map.jump_counts(POCHVEN_A, POCHVEN_B) == JumpCounts(1, None)
    assert small_map.jump_counts(ORIGIN, POCHVEN_A) == UNKNOWN_ROUTE


@pytest.mark.parametrize(
    "system, expected",
    [
        (ORIGIN, JumpCounts(0, 0)),
        (NULL_SEC, JumpCounts(0, None)),
        # Thera has stations and no gates, so a courier can begin and end there.
        (GATELESS, JumpCounts(0, None)),
    ],
)
def test_one_system_for_both_ends_is_zero_jumps(system, expected):
    assert _small_map().jump_counts(system, system) == expected


@pytest.mark.parametrize(
    "origin, destination",
    [
        (ORIGIN, NOT_ON_THE_MAP),
        (NOT_ON_THE_MAP, ORIGIN),
        (NOT_ON_THE_MAP, NOT_ON_THE_MAP),
        (None, DESTINATION),
        (ORIGIN, None),
        (None, None),
    ],
)
def test_an_end_the_map_does_not_hold_is_unknown_rather_than_zero(origin, destination):
    """None is an endpoint that never resolved to a system, such as a player structure.
    Two of those are not the same place."""
    assert _small_map().jump_counts(origin, destination) == UNKNOWN_ROUTE


@pytest.mark.parametrize(
    "security, expected",
    [
        (0.45, True),
        (1.0, True),
        (0.4499, False),
        (0.421, False),
        (0.0, False),
        (-1.0, False),
    ],
)
def test_high_sec_begins_where_eve_displays_half(security, expected):
    assert is_high_sec(security) is expected


def test_a_pair_is_searched_once_in_either_direction(monkeypatch):
    """Two distinct pairs, asked four times. Equal answers cannot reveal a missing memo, so
    this counts the searches: two per pair, one for each count."""
    searches = []
    real_search = route_graph._fewest_jumps

    def counting_search(neighbours, origin, destination):
        searches.append((origin, destination))
        return real_search(neighbours, origin, destination)

    monkeypatch.setattr(route_graph, "_fewest_jumps", counting_search)
    small_map = _small_map()

    assert small_map.jump_counts(ORIGIN, DESTINATION) == JumpCounts(2, 4)
    assert small_map.jump_counts(DESTINATION, ORIGIN) == JumpCounts(2, 4)
    assert small_map.jump_counts(ORIGIN, DETOUR_2) == JumpCounts(2, 2)
    assert small_map.jump_counts(ORIGIN, DETOUR_2) == JumpCounts(2, 2)

    assert len(searches) == 4


# --- Zarzakh ---

ZARZAKH = 30100000
TURNUR, G_0Q86, LONG_WAY_1, LONG_WAY_2, BEHIND_ZARZAKH = 41, 42, 43, 44, 45
# A pair is searched from its lower id, so only a higher one makes Zarzakh the origin.
ABOVE_ZARZAKH = 30100032


def _map_around_zarzakh() -> SolarSystemMap:
    """Turnur and G-0Q86 are two jumps apart through Zarzakh, or three without it."""
    links = [
        (TURNUR, ZARZAKH),
        (ZARZAKH, G_0Q86),
        (TURNUR, LONG_WAY_1),
        (LONG_WAY_1, LONG_WAY_2),
        (LONG_WAY_2, G_0Q86),
        (ZARZAKH, BEHIND_ZARZAKH),
        (TURNUR, ABOVE_ZARZAKH),
    ]
    neighbours = {system: set() for link in links for system in link}
    for one, other in links:
        neighbours[one].add(other)
        neighbours[other].add(one)
    return SolarSystemMap(dict.fromkeys(neighbours, -0.2), neighbours)


@pytest.mark.parametrize(
    "origin, destination, shortest",
    [
        (TURNUR, G_0Q86, 3),
        (G_0Q86, TURNUR, 3),
        # A delivery to or from Zarzakh itself needs only the one gate.
        (TURNUR, ZARZAKH, 1),
        (ZARZAKH, TURNUR, 1),
        (LONG_WAY_1, ZARZAKH, 2),
        (ZARZAKH, ZARZAKH, 0),
        (ZARZAKH, ABOVE_ZARZAKH, 2),
    ],
)
def test_a_route_may_begin_or_end_in_zarzakh_but_not_pass_through(
    origin, destination, shortest
):
    counts = _map_around_zarzakh().jump_counts(origin, destination)
    assert counts == JumpCounts(shortest, None)


def test_systems_joined_only_through_zarzakh_have_no_route():
    around_zarzakh = _map_around_zarzakh()
    assert around_zarzakh.jump_counts(TURNUR, BEHIND_ZARZAKH) == UNKNOWN_ROUTE
    assert around_zarzakh.jump_counts(ZARZAKH, BEHIND_ZARZAKH) == JumpCounts(1, None)


# --- Loading the committed files ---

HEADER = "system_id\tsecurity_status\tneighbour_ids"
VALID_ROWS = ["1\t0.9\t2 3", "2\t0.421\t1", "3\t1.0\t1", "9\t-0.99\t"]


def _write_map(
    directory, rows=VALID_ROWS, *, header=HEADER, newline="\n", **provenance
):
    path = directory / "solar_systems.tsv"
    path.write_bytes((newline.join([header, *rows]) + newline).encode())
    # Always matches the rows given, so that a test of any other rule reaches that rule.
    written = "\n".join([header, *rows]) + "\n"
    fields = {
        "format_version": 1,
        "complete": True,
        "source": "hand-built",
        "source_version": "test",
        "generated_at": "2026-12-22T00:00:00+00:00",
        "system_count": len(rows),
        "link_count": 2,
        "content_sha256": hashlib.sha256(written.encode()).hexdigest(),
    }
    fields.update(provenance)
    (directory / "solar_systems.provenance.json").write_text(json.dumps(fields))
    return path


def test_a_valid_file_loads_and_logs_what_it_loaded(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        loaded = load_solar_system_map(_write_map(tmp_path))

    assert loaded.jump_counts(2, 3) == JumpCounts(2, None)
    assert loaded.jump_counts(1, 3) == JumpCounts(1, 1)
    assert loaded.jump_counts(9, 9) == JumpCounts(0, None)
    assert [record.levelno for record in caplog.records] == [logging.INFO]
    assert "4 systems" in caplog.text


def test_a_checkout_that_rewrote_line_endings_still_loads(tmp_path):
    """git's autocrlf does this to a text file on Windows."""
    loaded = load_solar_system_map(_write_map(tmp_path, newline="\r\n"))
    assert loaded.jump_counts(2, 3) == JumpCounts(2, None)


def _assert_unusable(path, caplog, level, reason):
    """Every bad file has one outcome: unknown everywhere, and one line saying why."""
    with caplog.at_level(logging.INFO):
        loaded = load_solar_system_map(path)

    assert loaded.jump_counts(1, 3) == UNKNOWN_ROUTE
    assert loaded.jump_counts(1, 1) == UNKNOWN_ROUTE
    assert [record.levelno for record in caplog.records] == [level]
    message = caplog.records[0].getMessage()
    assert reason in message
    assert "jump counts are unknown" in message


def test_an_absent_file_makes_every_count_unknown(tmp_path, caplog):
    _assert_unusable(
        tmp_path / "solar_systems.tsv", caplog, logging.WARNING, "not been generated"
    )


@pytest.mark.parametrize("content", ["", "\n", HEADER + "\n"])
def test_an_empty_file_makes_every_count_unknown(tmp_path, caplog, content):
    path = tmp_path / "solar_systems.tsv"
    path.write_text(content)
    _assert_unusable(path, caplog, logging.WARNING, "is empty")


@pytest.mark.parametrize(
    "rows, provenance, reason",
    [
        # A one-constellation proof run would report real routes as non-existent.
        (VALID_ROWS, {"complete": False}, "partial"),
        (VALID_ROWS, {"format_version": 2}, "format version"),
        # A writer that recorded a size it did not write.
        (VALID_ROWS[:-1], {"system_count": 4}, "system"),
        (VALID_ROWS, {"link_count": 3}, "link"),
        # A neighbour with no row has no security status, so it would silently fail the
        # high-sec test.
        (["1\t0.9\t2 3", "2\t0.4\t1"], {"link_count": 2}, "3"),
        (["1\t0.9\t2", "2\t0.4\t"], {"link_count": 1}, "one way"),
        (["1\t0.9\t2", "2\tunknown\t1"], {"link_count": 1}, "line 3"),
        (["1\t0.9\t2", "2\tnan\t1"], {"link_count": 1}, "line 3"),
        (["1\t0.9\t2", "2\t0.4"], {"link_count": 1}, "line 3"),
        (["1\t0.9\t2", "2\t0.4\t1", "2\t0.4\t1"], {"link_count": 1}, "line 4"),
    ],
)
def test_an_unusable_file_makes_every_count_unknown(
    tmp_path, caplog, rows, provenance, reason
):
    path = _write_map(tmp_path, rows, **provenance)
    _assert_unusable(path, caplog, logging.ERROR, reason)


@pytest.mark.parametrize(
    "written, damaged",
    [
        # Still a well-formed map with the same rows and links: only the hash can tell.
        ("1\t0.9\t", "1\t0.09\t"),
        ("3\t1.0\t1", "3\t1.0\t1 "),
        ("9\t-0.99\t\n", ""),
    ],
    ids=["a security value", "whitespace alone", "a lost row"],
)
def test_a_map_changed_after_it_was_written_is_refused(
    tmp_path, caplog, written, damaged
):
    path = _write_map(tmp_path)
    content = path.read_text()
    assert content.count(written) == 1
    path.write_text(content.replace(written, damaged))
    _assert_unusable(path, caplog, logging.ERROR, "content")


def test_a_different_header_is_not_read_as_this_format(tmp_path, caplog):
    path = _write_map(tmp_path, header="solarSystemID\tsecurity\tneighbours")
    _assert_unusable(path, caplog, logging.ERROR, "header")


@pytest.mark.parametrize("sidecar", [None, "not json", "[]", "{}"])
def test_a_map_without_readable_provenance_is_not_trusted(tmp_path, caplog, sidecar):
    path = _write_map(tmp_path)
    provenance = tmp_path / "solar_systems.provenance.json"
    if sidecar is None:
        provenance.unlink()
    else:
        provenance.write_text(sidecar)
    _assert_unusable(path, caplog, logging.ERROR, "provenance")


def test_a_map_whose_provenance_records_no_hash_is_not_trusted(tmp_path, caplog):
    path = _write_map(tmp_path)
    provenance = tmp_path / "solar_systems.provenance.json"
    fields = json.loads(provenance.read_text())
    del fields["content_sha256"]
    provenance.write_text(json.dumps(fields))
    _assert_unusable(path, caplog, logging.ERROR, "content_sha256")


def test_the_process_loads_the_committed_file_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(
        route_graph, "SOLAR_SYSTEMS_FILE", tmp_path / "solar_systems.tsv"
    )
    route_graph.solar_system_map.cache_clear()
    try:
        with caplog.at_level(logging.WARNING):
            first = route_graph.solar_system_map()
            second = route_graph.solar_system_map()
        assert first is second
        assert len(caplog.records) == 1
    finally:
        route_graph.solar_system_map.cache_clear()
