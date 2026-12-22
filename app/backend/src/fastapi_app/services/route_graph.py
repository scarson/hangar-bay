# ABOUTME: Counts stargate jumps between solar systems, over the committed map in fastapi_app/data/.
# ABOUTME: Reads only that file (format: data/README.md); with no usable file every count is unknown.
import hashlib
import json
import logging
import math
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import AbstractSet, Mapping, NamedTuple, Optional

logger = logging.getLogger(__name__)

SOLAR_SYSTEMS_FILE = Path(__file__).resolve().parents[1] / "data" / "solar_systems.tsv"
FORMAT_VERSION = 1
HEADER = "system_id\tsecurity_status\tneighbour_ids"

# EVE displays security to one decimal and treats a displayed 0.5 as high-sec, so the
# cutoff on the underlying value is 0.45: Ahbazon's 0.421 displays as 0.4 and is low-sec.
HIGH_SEC_MINIMUM = 0.45

# Zarzakh. A pilot who enters by stargate can leave only by that same gate for six hours,
# and only sub-capital ships and the Orca may enter at all, so no hauler crosses it on the
# way to somewhere else. A courier can still begin or end there. The game's own autopilot
# avoids it, but ESI's /route/ does not (pitfall ESI-7, which cites CCP's pages).
NOT_THROUGH_ROUTES = frozenset({30100000})

# Distinct system pairs remembered per map. Couriers repeat a small set of routes (115 in
# The Forge covered 39 pairs), so this bounds memory rather than evicting live entries.
REMEMBERED_PAIRS = 16_384


class JumpCounts(NamedTuple):
    """Stargate jumps between two systems, by two routes.

    Neither route passes through Zarzakh, though either may begin or end there.
    `shortest` ignores security. `high_sec_only` never leaves high-sec, and is None when no
    such route exists. Both are None when the distance is unknown; zero is a real distance.
    """

    shortest: Optional[int]
    high_sec_only: Optional[int]


UNKNOWN_ROUTE = JumpCounts(None, None)


class UnusableMap(Exception):
    """The data file exists but cannot be trusted. The message says why."""


def is_high_sec(security: float) -> bool:
    return security >= HIGH_SEC_MINIMUM


def _fewest_jumps(
    neighbours: Mapping[int, AbstractSet[int]], origin: int, destination: int
) -> Optional[int]:
    """Breadth-first distance, or None when no route connects the two.

    A system in NOT_THROUGH_ROUTES can be reached, but the search never continues from it.
    """
    if origin == destination:
        return 0
    seen = {origin}
    frontier = deque([(origin, 0)])
    while frontier:
        system, jumps = frontier.popleft()
        for neighbour in neighbours[system]:
            if neighbour == destination:
                return jumps + 1
            if neighbour not in seen:
                seen.add(neighbour)
                if neighbour not in NOT_THROUGH_ROUTES:
                    frontier.append((neighbour, jumps + 1))
    return None


class SolarSystemMap:
    """Every solar system's security status and stargate neighbours.

    Links run both ways, so a pair has one answer whichever end is the origin. The map is
    static, so answers are remembered for as long as it is loaded.
    """

    def __init__(
        self,
        security: Mapping[int, float],
        neighbours: Mapping[int, AbstractSet[int]],
    ):
        self._security = security
        self._neighbours = neighbours
        self._high_sec_neighbours = {
            system: {n for n in linked if is_high_sec(security[n])}
            for system, linked in neighbours.items()
            if is_high_sec(security[system])
        }
        self._counts_for_pair = lru_cache(maxsize=REMEMBERED_PAIRS)(self._search_pair)

    def jump_counts(
        self, origin: Optional[int], destination: Optional[int]
    ) -> JumpCounts:
        """Jumps between two systems; unknown if either is None or not on the map."""
        if origin not in self._security or destination not in self._security:
            return UNKNOWN_ROUTE
        return self._counts_for_pair(min(origin, destination), max(origin, destination))

    def _search_pair(self, one: int, other: int) -> JumpCounts:
        shortest = _fewest_jumps(self._neighbours, one, other)
        both_ends_high_sec = (
            one in self._high_sec_neighbours and other in self._high_sec_neighbours
        )
        return JumpCounts(
            shortest,
            (
                _fewest_jumps(self._high_sec_neighbours, one, other)
                if both_ends_high_sec
                else None
            ),
        )


def _read_provenance(path: Path) -> dict:
    try:
        provenance = json.loads(path.read_text(encoding="utf-8"))
        version, complete, _, _, _ = (
            provenance[key]
            for key in (
                "format_version",
                "complete",
                "system_count",
                "link_count",
                "content_sha256",
            )
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UnusableMap(f"its provenance file is unreadable: {exc!r}") from exc
    if version != FORMAT_VERSION:
        raise UnusableMap(f"it is format version {version}, not {FORMAT_VERSION}")
    if complete is not True:
        raise UnusableMap("it is a partial map")
    return provenance


def _check_content(text: str, provenance: dict) -> None:
    """The map must be exactly what the writer wrote. A changed security value breaks no
    other rule, yet reroutes everything through that system.

    `text` has been read with line endings normalized to the writer's, so a checkout that
    converted them still matches.
    """
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != provenance["content_sha256"]:
        raise UnusableMap("its content is not what its provenance file recorded")


def _read_rows(lines: list[str]) -> tuple[dict[int, float], dict[int, frozenset[int]]]:
    if lines[0] != HEADER:
        raise UnusableMap("its header is not this format's")
    security: dict[int, float] = {}
    neighbours: dict[int, frozenset[int]] = {}
    for line_number, line in enumerate(lines[1:], start=2):
        try:
            id_text, security_text, neighbour_text = line.split("\t")
            system = int(id_text)
            status = float(security_text)
            linked = frozenset(int(part) for part in neighbour_text.split())
        except ValueError as exc:
            raise UnusableMap(f"line {line_number} is malformed") from exc
        if system in security or not math.isfinite(status):
            raise UnusableMap(f"line {line_number} is malformed")
        security[system] = status
        neighbours[system] = linked
    return security, neighbours


def _check_links(neighbours: Mapping[int, AbstractSet[int]]) -> None:
    """Every link must lead to a system on the map, and lead back."""
    for system, linked in neighbours.items():
        for neighbour in linked:
            if neighbour not in neighbours:
                raise UnusableMap(
                    f"system {system} links to {neighbour}, which has no row"
                )
            if system not in neighbours[neighbour]:
                raise UnusableMap(f"the link {system} to {neighbour} runs one way")


def _check_counts(neighbours: Mapping[int, AbstractSet[int]], provenance: dict) -> None:
    """The row and link counts must match what the writer recorded, or rows are missing."""
    links = sum(len(linked) for linked in neighbours.values()) // 2
    for name, found, expected in (
        ("systems", len(neighbours), provenance["system_count"]),
        ("links", links, provenance["link_count"]),
    ):
        if found != expected:
            raise UnusableMap(f"it holds {found} {name} where {expected} were written")


def load_solar_system_map(path: Path) -> SolarSystemMap:
    """Load the map, or an empty one that answers "unknown" to everything.

    Never raises for a missing or bad file: jump counts are one derived figure, and losing
    them must not cost the ingestion run. Each outcome logs exactly one line.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning(
            "Courier jump counts are unknown: %s has not been generated "
            "(see the README beside it).",
            path,
        )
        return SolarSystemMap({}, {})
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("Courier jump counts are unknown: %s is unreadable: %r", path, exc)
        return SolarSystemMap({}, {})

    lines = text.splitlines()
    if not any(lines[1:]):
        logger.warning("Courier jump counts are unknown: %s is empty.", path)
        return SolarSystemMap({}, {})

    try:
        provenance = _read_provenance(path.with_suffix(".provenance.json"))
        _check_content(text, provenance)
        security, neighbours = _read_rows(lines)
        _check_links(neighbours)
        _check_counts(neighbours, provenance)
    except UnusableMap as exc:
        logger.error(
            "Courier jump counts are unknown: %s cannot be used: %s.", path, exc
        )
        return SolarSystemMap({}, {})

    logger.info(
        "Loaded %s systems and %s links from %s.",
        provenance["system_count"],
        provenance["link_count"],
        path.name,
    )
    return SolarSystemMap(security, neighbours)


@lru_cache(maxsize=1)
def solar_system_map() -> SolarSystemMap:
    """The committed map, loaded on first use and shared by the process."""
    return load_solar_system_map(SOLAR_SYSTEMS_FILE)
