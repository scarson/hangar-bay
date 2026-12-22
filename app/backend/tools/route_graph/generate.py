# ABOUTME: Command line for generating the solar-system map: crawl, then write the data file.
# ABOUTME: Run as `pdm run generate-solar-system-map`; see src/fastapi_app/data/README.md.
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

import httpx

from . import esi_source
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
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--all", action="store_true", help="every solar system: about 22,500 requests"
    )
    scope.add_argument(
        "--constellation",
        type=int,
        metavar="ID",
        help="one constellation, to try the script out; needs --output",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=COMMITTED_FILE,
        help="where to write the map (default: the file the application reads)",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        help="where to keep progress, so that a rerun continues",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        choices=range(1, 11),
        metavar="1-10",
        help="requests in flight at once (default: 4)",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    environ: Mapping[str, str] = os.environ,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    now: Callable[[], datetime] = _utc_now,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    scope = esi_source.Scope(args.constellation)

    # Read from the environment alone. Falling back to src/.env would send whatever the
    # local app happens to be configured with, unnoticed, on some 22,500 requests.
    user_agent = environ.get("ESI_USER_AGENT", "").strip()
    if not user_agent:
        parser.error(
            "set ESI_USER_AGENT in the environment to a name and contact for CCP to reach "
            "you on. Nothing was requested."
        )
    output = args.output.resolve()
    if not scope.complete and output.parent == COMMITTED_FILE.parent:
        parser.error(
            "a single constellation is a partial map, which the application refuses. "
            f"Use --output to write it outside {COMMITTED_FILE.parent}."
        )
    if not output.parent.is_dir():
        parser.error(f"--output: {output.parent} is not a directory")
    checkpoint_path = args.checkpoint or Path(__file__).with_name(
        f".crawl-{str(scope).replace(' ', '-')}.jsonl"
    )

    try:
        checkpoint = esi_source.Checkpoint.open(checkpoint_path, scope, now())
        systems = asyncio.run(
            esi_source.crawl_solar_systems(
                scope,
                checkpoint,
                user_agent=user_agent,
                concurrency=args.concurrency,
                now=now,
                report=print,
                transport=transport,
            )
        )
    except esi_source.CrawlStopped as stopped:
        print(f"Stopped: {stopped}", file=sys.stderr)
        return 1

    try:
        write_solar_systems(
            output,
            systems,
            Provenance(
                source=esi_source.SOURCE,
                source_version=esi_source.SOURCE_VERSION,
                scope=str(scope),
                complete=scope.complete,
                generated_at=now(),
            ),
        )
    except ValueError as refused:
        print(
            f"Not written: {refused}. The map may have changed during the crawl; delete "
            f"{checkpoint_path} and start again.",
            file=sys.stderr,
        )
        return 1

    checkpoint_path.unlink()
    print(f"Wrote {len(systems)} systems to {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
