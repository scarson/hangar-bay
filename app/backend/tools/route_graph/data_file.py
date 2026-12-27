# ABOUTME: Writes the solar-system map file and its provenance sidecar, whatever the source.
# ABOUTME: The format is documented in src/fastapi_app/data/README.md, next to the output.
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

FORMAT_VERSION = 1
HEADER = "system_id\tsecurity_status\tneighbour_ids"


@dataclass(frozen=True)
class SolarSystem:
    """One solar system, and the systems its stargates lead to."""

    system_id: int
    security_status: float
    neighbour_ids: frozenset[int]


@dataclass(frozen=True)
class Provenance:
    """Where a map came from. `scope` says what was asked for; only "all" is complete."""

    source: str
    source_version: str
    scope: str
    complete: bool
    generated_at: datetime


def _require_two_way_links(systems: list[SolarSystem]) -> None:
    links = {(s.system_id, neighbour) for s in systems for neighbour in s.neighbour_ids}
    unreturned = sorted(link for link in links if link[::-1] not in links)
    if unreturned:
        listed = ", ".join(f"{one} to {other}" for one, other in unreturned[:5])
        raise ValueError(f"{len(unreturned)} link(s) do not lead back: {listed}")


def write_solar_systems(
    path: Path, systems: Iterable[SolarSystem], provenance: Provenance
) -> None:
    """Write the map to `path` and its provenance beside it.

    The map's bytes depend only on the systems, never on their order or on when this ran,
    so a refresh diff shows exactly what changed in the source.
    """
    ordered = sorted(systems, key=lambda system: system.system_id)
    if not ordered:
        raise ValueError("refusing to write a map with no systems")
    _require_two_way_links(ordered)

    rows = [
        f"{s.system_id}\t{float(s.security_status)!r}\t"
        + " ".join(str(neighbour) for neighbour in sorted(s.neighbour_ids))
        for s in ordered
    ]
    content = ("\n".join([HEADER, *rows]) + "\n").encode("utf-8")
    sidecar = {
        "format_version": FORMAT_VERSION,
        "source": provenance.source,
        "source_version": provenance.source_version,
        "scope": provenance.scope,
        "complete": provenance.complete,
        "generated_at": provenance.generated_at.isoformat(timespec="seconds"),
        "system_count": len(ordered),
        "connected_system_count": sum(1 for s in ordered if s.neighbour_ids),
        "link_count": sum(len(s.neighbour_ids) for s in ordered) // 2,
        "content_sha256": hashlib.sha256(content).hexdigest(),
    }
    path.write_bytes(content)
    path.with_suffix(".provenance.json").write_text(
        json.dumps(sidecar, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
