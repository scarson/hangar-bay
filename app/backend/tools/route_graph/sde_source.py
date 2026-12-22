# ABOUTME: Reads solar systems and stargates from CCP's Static Data Export into SolarSystem records.
# ABOUTME: The only part of the map's data path that knows about the SDE; swap it to change source.
import gzip
import json
import zlib
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

import httpx

from .data_file import SolarSystem

SDE_ROOT = "https://sde.evetech.net"
SOURCE = f"CCP Static Data Export ({SDE_ROOT})"

# Names the tool and nobody: it runs by hand, and makes a handful of requests.
USER_AGENT = "solar-system-map-generator/1.0"
TIMEOUT_SECONDS = 60.0


class UnusableExport(Exception):
    """The export could not be fetched, or does not add up. The message says why."""


@dataclass(frozen=True)
class Export:
    """Every solar system in one release of the SDE."""

    version: str
    systems: list[SolarSystem]


@dataclass(frozen=True)
class _Table:
    name: str
    url: str
    # Where `url` has to lead: content is addressed by the version the index gives it.
    content_url: str


@dataclass(frozen=True)
class _Release:
    version: str
    systems: _Table
    stargates: _Table


@dataclass(frozen=True)
class _Stargate:
    system_id: int
    destination_system_id: int
    destination_stargate_id: int


def _field(record, name: str, *types: type):
    """`record[name]`, provided it is exactly one of `types`: True is not an integer."""
    value = record.get(name) if isinstance(record, dict) else None
    if type(value) not in types:
        raise UnusableExport(f"{name} is missing or malformed in {record!r:.200}")
    return value


def _latest_release(client: httpx.Client) -> _Release:
    """Which release is current, and where its two tables are.

    Taking both addresses from one index, and holding them to its release, keeps the
    tables from describing two different maps when CCP publishes in between.
    """
    try:
        response = client.get("/tranquility/latest/").raise_for_status()
        index = response.json()
    except httpx.HTTPError as exc:
        raise UnusableExport(f"the release index: {exc!r}") from exc
    except ValueError as exc:
        raise UnusableExport(f"the release index is not JSON: {exc}") from exc

    # Several releases can share a build number, so the release is what identifies one.
    release = _field(index, "release", str)
    build = _field(index, "buildNumber", int)
    tables = _field(index, "tables", dict)

    def table(name: str) -> _Table:
        entry = _field(tables, name, dict)
        version = _field(entry, "version", str)
        url = _field(_field(entry, "jsonl", dict), "url", str)
        if not url.startswith(f"{SDE_ROOT}/tranquility/{release}/"):
            raise UnusableExport(f"{name} is not part of release {release}: {url}")
        return _Table(name, url, f"{SDE_ROOT}/blobs/{version}.jsonl")

    return _Release(
        version=f"release {release}, build {build}",
        systems=table("mapSolarSystems"),
        stargates=table("mapStargates"),
    )


def _records(client: httpx.Client, table: _Table) -> list:
    """Every record of one table.

    Unpacked here rather than by httpx, which accepts a gzip stream that stops early.
    """
    try:
        with client.stream("GET", table.url) as response:
            response.raise_for_status()
            if str(response.url) != table.content_url:
                raise UnusableExport(
                    f"{table.name} came from {response.url}, but the release index "
                    f"promises {table.content_url}"
                )
            packed = b"".join(response.iter_raw())
        lines = gzip.decompress(packed).split(b"\n")
        # Every line ends in a newline, so anything after the last one is a cut-off record.
        if lines.pop():
            raise UnusableExport(f"{table.name} is cut off")
        records = [json.loads(line) for line in lines]
    except httpx.HTTPError as exc:
        raise UnusableExport(f"{table.name}: {exc!r}") from exc
    except (EOFError, OSError, zlib.error, ValueError) as exc:
        raise UnusableExport(f"{table.name} is damaged: {exc!r}") from exc
    if not records:
        raise UnusableExport(f"{table.name} holds no records")
    return records


def _add_once(table: dict, key: int, value, kind: str) -> None:
    if key in table:
        raise UnusableExport(f"{kind} {key} appears twice")
    table[key] = value


def _read_systems(records: list) -> tuple[dict[int, float], dict[int, set[int]]]:
    """Each system's security status, and the stargates it says it has."""
    security: dict[int, float] = {}
    listed_stargates: dict[int, set[int]] = {}
    for record in records:
        system_id = _field(record, "solarSystemID", int)
        # Whole numbers are written without a decimal point: -1 rather than -1.0.
        status = _field(record, "securityStatus", int, float)
        if not -1 <= status <= 1:
            raise UnusableExport(f"securityStatus is out of range in {record!r:.200}")
        stargate_ids = _field(record, "stargateIDs", list)
        if any(type(stargate_id) is not int for stargate_id in stargate_ids):
            raise UnusableExport(f"stargateIDs is malformed in {record!r:.200}")
        _add_once(security, system_id, float(status), "system")
        listed_stargates[system_id] = set(stargate_ids)
    return security, listed_stargates


def _read_stargates(records: list) -> dict[int, _Stargate]:
    stargates: dict[int, _Stargate] = {}
    for record in records:
        destination = _field(record, "destination", dict)
        stargate = _Stargate(
            system_id=_field(record, "solarSystemID", int),
            destination_system_id=_field(destination, "solarSystemID", int),
            destination_stargate_id=_field(destination, "stargateID", int),
        )
        _add_once(stargates, _field(record, "stargateID", int), stargate, "stargate")
    return stargates


def _join(systems_table: list, stargates_table: list) -> list[SolarSystem]:
    """Link each system to the ones its stargates lead to.

    The two tables describe every stargate twice over, so each is checked against the
    other: a table that lost records, or that belongs to a different map, disagrees.
    """
    security, listed_stargates = _read_systems(systems_table)
    stargates = _read_stargates(stargates_table)

    found_stargates: dict[int, set[int]] = defaultdict(set)
    neighbours: dict[int, set[int]] = defaultdict(set)
    for stargate_id, gate in stargates.items():
        for system_id in (gate.system_id, gate.destination_system_id):
            if system_id not in security:
                raise UnusableExport(
                    f"stargate {stargate_id} joins system {system_id}, which is not in "
                    "mapSolarSystems"
                )
        back = stargates.get(gate.destination_stargate_id)
        if back != _Stargate(gate.destination_system_id, gate.system_id, stargate_id):
            raise UnusableExport(
                f"stargate {stargate_id} leads to {gate.destination_stargate_id}, which "
                "does not lead back"
            )
        found_stargates[gate.system_id].add(stargate_id)
        neighbours[gate.system_id].add(gate.destination_system_id)

    for system_id, listed in listed_stargates.items():
        if listed != found_stargates[system_id]:
            raise UnusableExport(
                f"system {system_id} lists stargates {sorted(listed)}, but mapStargates "
                f"has {sorted(found_stargates[system_id])}"
            )
    return [
        SolarSystem(system_id, status, frozenset(neighbours[system_id]))
        for system_id, status in security.items()
    ]


def read_latest_export(transport: Optional[httpx.BaseTransport] = None) -> Export:
    """Download the current release's two map tables and join them."""
    with httpx.Client(
        base_url=SDE_ROOT,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
        # Both /latest/ and every table address answer with a redirect.
        follow_redirects=True,
        timeout=TIMEOUT_SECONDS,
        transport=transport,
    ) as client:
        release = _latest_release(client)
        systems_table = _records(client, release.systems)
        stargates_table = _records(client, release.stargates)
    return Export(release.version, _join(systems_table, stargates_table))
