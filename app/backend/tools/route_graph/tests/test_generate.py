# ABOUTME: Tests the map generator end to end through its command line, against an in-memory SDE.
# ABOUTME: Covers what is requested and written, and every export it must refuse without writing.
import gzip
import json
from datetime import datetime, timezone

import httpx
import pytest

from route_graph import generate
from route_graph.tests.fake_sde import (
    DEAD_END,
    GATE_TOWN,
    HUB,
    INDEX_PATH,
    RELEASE,
    ROOT,
    STARGATES_CONTENT_PATH,
    STARGATES_PATH,
    SYSTEMS_CONTENT_PATH,
    SYSTEMS_PATH,
    WORMHOLE,
    FakeSDE,
    gzipped,
    packed_lines,
)

FULL_MAP = (
    "system_id\tsecurity_status\tneighbour_ids\n"
    f"{HUB}\t0.9459\t{GATE_TOWN}\n"
    f"{GATE_TOWN}\t0.420965\t{HUB} {DEAD_END}\n"
    f"{DEAD_END}\t-1.0\t{GATE_TOWN}\n"
    f"{WORMHOLE}\t-0.99\t\n"
)


class Generator:
    """One output directory and one fake SDE, run as many times as a test needs."""

    def __init__(self, directory):
        self.sde = FakeSDE()
        self.directory = directory
        self.output = directory / "solar_systems.tsv"
        self.now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

    def run(self) -> int:
        return generate.main(
            ["--output", str(self.output)],
            transport=self.sde.transport,
            now=lambda: self.now,
        )

    def provenance(self) -> dict:
        return json.loads(self.output.with_suffix(".provenance.json").read_text())


@pytest.fixture
def generator(tmp_path) -> Generator:
    return Generator(tmp_path)


def test_it_writes_the_map_and_the_release_it_came_from(generator):
    assert generator.run() == 0

    assert generator.output.read_text() == FULL_MAP
    provenance = generator.provenance()
    assert provenance["source"] == "CCP Static Data Export (https://sde.evetech.net)"
    assert provenance["source_version"] == "release 20261217T111834Z, build 3857798"
    assert (provenance["scope"], provenance["complete"]) == ("all", True)
    assert provenance["generated_at"] == "2026-12-22T12:00:00+00:00"
    assert (provenance["system_count"], provenance["link_count"]) == (4, 2)


def test_it_downloads_only_the_two_tables_the_release_index_names(generator):
    generator.run()
    assert generator.sde.paths == [
        INDEX_PATH,
        f"/tranquility/{RELEASE}/",
        SYSTEMS_PATH,
        SYSTEMS_CONTENT_PATH,
        STARGATES_PATH,
        STARGATES_CONTENT_PATH,
    ]


def test_every_request_names_the_tool_and_nobody(generator):
    generator.run()
    sent = {request.headers["User-Agent"] for request in generator.sde.requests}
    assert sent == {"solar-system-map-generator/1.0"}


def test_the_map_does_not_depend_on_the_order_of_the_records(generator):
    generator.run()
    generator.sde.systems.reverse()
    generator.sde.stargates.reverse()
    generator.now = datetime(2027, 1, 1, tzinfo=timezone.utc)

    assert generator.run() == 0

    assert generator.output.read_bytes() == FULL_MAP.encode()


def test_an_output_directory_that_does_not_exist_is_caught_before_any_request(
    generator, capsys
):
    generator.output = generator.directory / "missing" / "solar_systems.tsv"
    with pytest.raises(SystemExit):
        generator.run()
    assert "missing" in capsys.readouterr().err
    assert generator.sde.requests == []


# --- Exports it must refuse ---
#
# Each function spoils one thing; the pair's second half is what the message must name.


def _drop(table: str, field: str):
    def spoil(sde):
        del getattr(sde, table)[1][field]

    return spoil


def _set(table: str, field: str, value):
    def spoil(sde):
        getattr(sde, table)[1][field] = value

    return spoil


def _drop_destination(field: str):
    def spoil(sde):
        del sde.stargates[1]["destination"][field]

    return spoil


def _set_destination(system_id: int, stargate_id: int):
    def spoil(sde):
        sde.stargates[1]["destination"] = {
            "solarSystemID": system_id,
            "stargateID": stargate_id,
        }

    return spoil


def _lose_last_stargate(sde):
    sde.stargates.pop()


def _lose_both_stargates_of_a_link(sde):
    """What is left agrees with itself, so only the systems table can show the loss."""
    del sde.stargates[2:]


def _lose_a_system_with_gates(sde):
    del sde.systems[2]


def _unlisted_stargate(sde):
    """A gate pair the systems table has not heard of: the two tables disagree."""
    sde.systems[1]["stargateIDs"].remove(50000003)


def _repeat(table: str):
    def spoil(sde):
        records = getattr(sde, table)
        records.append(dict(records[0]))

    return spoil


def _not_a_record(sde):
    sde.systems.append([])


def _no_systems(sde):
    sde.systems, sde.stargates = [], []


@pytest.mark.parametrize(
    "spoil, named",
    [
        (_drop("systems", "solarSystemID"), "solarSystemID"),
        (_drop("systems", "securityStatus"), "securityStatus"),
        (_drop("systems", "stargateIDs"), "stargateIDs"),
        (_set("systems", "solarSystemID", "30000002"), "solarSystemID"),
        (_set("systems", "stargateIDs", ["50000002", "50000003"]), "stargateIDs"),
        (_set("systems", "stargateIDs", [{"stargateID": 50000002}]), "stargateIDs"),
        (_set("systems", "securityStatus", None), "securityStatus"),
        (_set("systems", "securityStatus", True), "securityStatus"),
        (_set("systems", "securityStatus", float("nan")), "securityStatus"),
        (_set("systems", "securityStatus", 42.0965), "securityStatus"),
        (_drop("stargates", "stargateID"), "stargateID"),
        (_drop("stargates", "solarSystemID"), "solarSystemID"),
        (_drop("stargates", "destination"), "destination"),
        (_set("stargates", "destination", 30000001), "destination"),
        (_drop_destination("solarSystemID"), "solarSystemID"),
        (_drop_destination("stargateID"), "stargateID"),
        (_set_destination(30999999, 50999999), "lead back"),
        (_set_destination(DEAD_END, 50000004), "lead back"),
        (_set("stargates", "solarSystemID", 30999999), "lead back"),
        (_lose_last_stargate, "50000004"),
        (_lose_both_stargates_of_a_link, f"system {GATE_TOWN} lists stargates"),
        (_lose_a_system_with_gates, f"joins system {DEAD_END}"),
        (_unlisted_stargate, str(GATE_TOWN)),
        (_repeat("systems"), "twice"),
        (_repeat("stargates"), "twice"),
        (_not_a_record, "solarSystemID"),
        (_no_systems, "mapSolarSystems holds no records"),
    ],
)
def test_an_export_that_does_not_add_up_is_refused(generator, capsys, spoil, named):
    spoil(generator.sde)
    assert generator.run() == 1
    assert named in capsys.readouterr().err
    assert list(generator.directory.iterdir()) == []


def _index_without(*path: str):
    def spoil(sde):
        *parents, last = path
        target = sde.index
        for key in parents:
            target = target[key]
        del target[last]

    return spoil


def _stargates_from_another_release(sde):
    other = f"{ROOT}/tranquility/20261216T110833Z/mapStargates.jsonl"
    sde.index["tables"]["mapStargates"]["jsonl"]["url"] = other


@pytest.mark.parametrize(
    "spoil, named",
    [
        (_index_without("release"), "release"),
        (_index_without("buildNumber"), "buildNumber"),
        (_index_without("tables"), "tables"),
        (_index_without("tables", "mapStargates"), "mapStargates"),
        (_index_without("tables", "mapSolarSystems", "version"), "version"),
        (_index_without("tables", "mapSolarSystems", "jsonl"), "jsonl"),
        (_index_without("tables", "mapSolarSystems", "jsonl", "url"), "url"),
        (_stargates_from_another_release, "20261216T110833Z"),
    ],
)
def test_an_index_that_does_not_name_one_release_is_refused_before_downloading(
    generator, capsys, spoil, named
):
    spoil(generator.sde)
    assert generator.run() == 1
    assert named in capsys.readouterr().err
    assert SYSTEMS_PATH not in generator.sde.paths
    assert list(generator.directory.iterdir()) == []


WHOLE = packed_lines(FakeSDE().systems)
LINES = gzip.decompress(WHOLE)


@pytest.mark.parametrize(
    "body",
    [
        WHOLE[:-20],
        # Cut before it was packed: mid-record, and just before a line's newline.
        gzip.compress(LINES[:-20]),
        gzip.compress(LINES[:-1]),
        LINES,
        gzip.compress(b""),
    ],
    ids=[
        "cut download",
        "cut mid-record",
        "cut before newline",
        "not gzip",
        "empty",
    ],
)
def test_a_damaged_table_is_refused(generator, capsys, body):
    generator.sde.answers[SYSTEMS_CONTENT_PATH] = gzipped(body)
    assert generator.run() == 1
    assert "mapSolarSystems" in capsys.readouterr().err
    assert list(generator.directory.iterdir()) == []


@pytest.mark.parametrize("path", [INDEX_PATH, SYSTEMS_PATH, STARGATES_CONTENT_PATH])
@pytest.mark.parametrize(
    "answer, named",
    [
        (httpx.Response(503), "503"),
        (httpx.Response(404), "404"),
        (httpx.ConnectError("connection refused"), "connection refused"),
    ],
)
def test_a_failed_request_stops_it(generator, capsys, path, answer, named):
    generator.sde.answers[path] = answer
    assert generator.run() == 1
    assert named in capsys.readouterr().err
    assert list(generator.directory.iterdir()) == []


@pytest.mark.parametrize(
    "elsewhere",
    [
        "/blobs/0ld0.jsonl",
        "/tranquility/20261216T110833Z/mapSolarSystems.jsonl",
        f"https://other.example{SYSTEMS_CONTENT_PATH}",
    ],
    ids=["other content", "other release", "other host"],
)
def test_a_table_that_redirects_to_other_content_is_refused(
    generator, capsys, elsewhere
):
    """The content is sound, and would be written under the wrong release's name."""
    sde = generator.sde
    sde.answers[SYSTEMS_PATH] = httpx.Response(302, headers={"Location": elsewhere})
    sde.answers[httpx.URL(elsewhere).path] = gzipped(packed_lines(sde.systems))

    assert generator.run() == 1

    assert "mapSolarSystems" in capsys.readouterr().err
    assert list(generator.directory.iterdir()) == []


def test_an_index_that_is_not_json_is_refused(generator, capsys):
    generator.sde.answers[INDEX_PATH] = httpx.Response(200, text="<html>")
    assert generator.run() == 1
    assert "index" in capsys.readouterr().err


def test_a_refused_export_leaves_the_previous_map_alone(generator):
    generator.run()
    before = {path.name: path.read_bytes() for path in generator.directory.iterdir()}
    _lose_last_stargate(generator.sde)

    assert generator.run() == 1

    after = {path.name: path.read_bytes() for path in generator.directory.iterdir()}
    assert after == before
