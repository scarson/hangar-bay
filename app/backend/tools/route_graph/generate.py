# ABOUTME: Command line for generating the solar-system map: read the SDE, then write the data file.
# ABOUTME: Run as `pdm run generate-solar-system-map`; see src/fastapi_app/data/README.md.
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

import httpx

from . import sde_source
from .data_file import Provenance, write_solar_systems

BACKEND = Path(__file__).resolve().parents[2]
COMMITTED_FILE = BACKEND / "src" / "fastapi_app" / "data" / "solar_systems.tsv"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generate-solar-system-map",
        description="Generate the solar-system map that courier jump counts come from.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=COMMITTED_FILE,
        help="where to write the map (default: the file the application reads)",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    transport: Optional[httpx.BaseTransport] = None,
    now: Callable[[], datetime] = _utc_now,
) -> int:
    parser = _parser()
    output = parser.parse_args(argv).output.resolve()
    if not output.parent.is_dir():
        parser.error(f"--output: {output.parent} is not a directory")

    try:
        export = sde_source.read_latest_export(transport)
        write_solar_systems(
            output,
            export.systems,
            Provenance(
                source=sde_source.SOURCE,
                source_version=export.version,
                scope="all",
                complete=True,
                generated_at=now(),
            ),
        )
    except (sde_source.UnusableExport, ValueError) as refused:
        print(f"Not written: {refused}", file=sys.stderr)
        return 1

    print(f"Wrote {len(export.systems)} systems to {output} ({export.version})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
