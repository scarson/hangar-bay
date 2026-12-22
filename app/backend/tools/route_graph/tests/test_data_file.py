# ABOUTME: Tests the solar-system map writer, including that the application's loader reads its output.
# ABOUTME: The format itself is documented in src/fastapi_app/data/README.md.
import hashlib
import json
from datetime import datetime, timezone

import pytest

from fastapi_app.services.route_graph import JumpCounts, load_solar_system_map
from route_graph.data_file import Provenance, SolarSystem, write_solar_systems

# Security values with every digit a float can carry, so that any rounding shows.
SYSTEMS = [
    SolarSystem(30000144, 0.9531123042106628, frozenset({30000142, 30000139})),
    SolarSystem(30000142, 0.4209645688533783, frozenset({30000144})),
    SolarSystem(31000005, -0.9900000095367432, frozenset()),
    SolarSystem(30000139, 1.0, frozenset({30000144})),
]


def _provenance(**overrides) -> Provenance:
    fields = dict(
        source="Hand-built",
        source_version="release 7",
        scope="all",
        complete=True,
        generated_at=datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc),
    )
    fields.update(overrides)
    return Provenance(**fields)


def test_the_file_is_sorted_and_keeps_security_at_full_precision(tmp_path):
    path = tmp_path / "solar_systems.tsv"
    write_solar_systems(path, SYSTEMS, _provenance())

    assert path.read_bytes() == (
        b"system_id\tsecurity_status\tneighbour_ids\n"
        b"30000139\t1.0\t30000144\n"
        b"30000142\t0.4209645688533783\t30000144\n"
        b"30000144\t0.9531123042106628\t30000139 30000142\n"
        b"31000005\t-0.9900000095367432\t\n"
    )


def test_the_sidecar_records_where_the_map_came_from_and_its_size(tmp_path):
    path = tmp_path / "solar_systems.tsv"
    write_solar_systems(path, SYSTEMS, _provenance())

    assert json.loads((tmp_path / "solar_systems.provenance.json").read_text()) == {
        "format_version": 1,
        "source": "Hand-built",
        "source_version": "release 7",
        "scope": "all",
        "complete": True,
        "generated_at": "2026-12-22T09:30:00+00:00",
        "system_count": 4,
        "connected_system_count": 3,
        "link_count": 2,
        "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def test_regenerating_an_unchanged_map_changes_only_the_sidecar(tmp_path):
    path = tmp_path / "solar_systems.tsv"
    write_solar_systems(path, SYSTEMS, _provenance())
    first = path.read_bytes()

    write_solar_systems(
        path,
        reversed(SYSTEMS),
        _provenance(generated_at=datetime(2027, 1, 1, tzinfo=timezone.utc)),
    )

    assert path.read_bytes() == first


def test_the_application_reads_what_this_writes(tmp_path):
    """The writer and the loader share no code, so this is what holds them to one format."""
    path = tmp_path / "solar_systems.tsv"
    write_solar_systems(path, SYSTEMS, _provenance())

    loaded = load_solar_system_map(path)

    assert loaded.jump_counts(30000139, 30000144) == JumpCounts(1, 1)
    assert loaded.jump_counts(30000139, 30000142) == JumpCounts(2, None)
    assert loaded.jump_counts(31000005, 31000005) == JumpCounts(0, None)


@pytest.mark.parametrize(
    "systems",
    [
        [SolarSystem(1, 0.9, frozenset({2})), SolarSystem(2, 0.9, frozenset())],
        [SolarSystem(1, 0.9, frozenset({2}))],
    ],
    ids=["one-way link", "neighbour not in the map"],
)
def test_a_link_that_does_not_lead_back_is_refused_and_nothing_is_written(
    tmp_path, systems
):
    path = tmp_path / "solar_systems.tsv"
    with pytest.raises(ValueError, match="1 to 2"):
        write_solar_systems(path, systems, _provenance())
    assert list(tmp_path.iterdir()) == []


def test_an_empty_map_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no systems"):
        write_solar_systems(tmp_path / "solar_systems.tsv", [], _provenance())
