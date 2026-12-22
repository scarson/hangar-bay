# ABOUTME: Crawls solar systems and stargates from ESI into source-neutral SolarSystem records.
# ABOUTME: The only part of the map's data path that knows about ESI; swap it to change source.
import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Optional

import httpx

from .data_file import SolarSystem

ESI_ROOT = "https://esi.evetech.net"

# Not Settings.ESI_COMPATIBILITY_DATE, deliberately. ESI has no /universe/systems or
# /universe/stargates from 2026-11-19 on, so when the application's date moves past that,
# this one has to stay behind.
COMPATIBILITY_DATE = "2026-07-21"

SOURCE = f"ESI ({ESI_ROOT})"
SOURCE_VERSION = f"X-Compatibility-Date {COMPATIBILITY_DATE}"

RATE_LIMIT_STATUSES = frozenset({420, 429})
# Used when ESI rate-limits without saying for how long; its error window is 60 seconds.
DEFAULT_RATE_LIMIT_WAIT = timedelta(seconds=60)

ATTEMPTS = 3
TIMEOUT_SECONDS = 30.0
PROGRESS_EVERY = 500

_sleep = asyncio.sleep


class CrawlStopped(Exception):
    """The crawl cannot continue now. Everything fetched so far is in the checkpoint."""


class _PassingFault(Exception):
    """A failure worth asking again about: a server error or a broken connection."""


@dataclass(frozen=True)
class Scope:
    """Which systems to crawl: every one, or one constellation's."""

    constellation_id: Optional[int] = None

    @property
    def complete(self) -> bool:
        return self.constellation_id is None

    def __str__(self) -> str:
        return "all" if self.complete else f"constellation {self.constellation_id}"


@dataclass
class Checkpoint:
    """What a crawl has learned, appended to a file line by line as answers arrive."""

    path: Path
    system_ids: Optional[list[int]] = None
    systems: dict[int, tuple[float, list[int]]] = field(default_factory=dict)
    stargates: dict[int, int] = field(default_factory=dict)
    resume_at: Optional[datetime] = None

    @classmethod
    def open(cls, path: Path, scope: Scope, now: datetime) -> "Checkpoint":
        """Resume the crawl recorded at `path`, or begin one there."""
        checkpoint = cls(path)
        identity = {
            "record": "crawl",
            "scope": str(scope),
            "compatibility_date": COMPATIBILITY_DATE,
        }
        content = path.read_bytes() if path.exists() else b""
        # A crawl killed mid-write leaves a last line with no newline. Drop it from the
        # file too, or the next record would be appended to the fragment.
        whole = content[: content.rfind(b"\n") + 1]
        if not content:
            checkpoint.record(**identity, started_at=now.isoformat())
            return checkpoint
        try:
            first, *rest = [json.loads(line) for line in whole.splitlines()]
            found = {key: first[key] for key in identity}
            for entry in rest:
                checkpoint._apply(entry)
        except (ValueError, KeyError, TypeError) as exc:
            raise CrawlStopped(f"{path} is not a readable checkpoint: {exc!r}") from exc
        if found != identity:
            raise CrawlStopped(
                f"the checkpoint at {path} belongs to a different crawl (scope "
                f"{found['scope']}, compatibility date {found['compatibility_date']}). "
                "Delete it, or name another with --checkpoint."
            )
        if len(whole) < len(content):
            path.write_bytes(whole)
        return checkpoint

    def record(self, **entry) -> None:
        self._apply(entry)
        with self.path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(entry) + "\n")

    def _apply(self, entry: dict) -> None:
        kind = entry["record"]
        if kind == "system_ids":
            self.system_ids = entry["ids"]
        elif kind == "system":
            self.systems[entry["id"]] = (entry["security_status"], entry["stargates"])
        elif kind == "stargate":
            self.stargates[entry["id"]] = entry["destination_system_id"]
        elif kind == "rate_limited":
            self.resume_at = datetime.fromisoformat(entry["resume_at"])
        elif kind != "crawl":
            raise ValueError(f"unknown record {kind!r}")


def _rate_limit_wait(headers: httpx.Headers, now: datetime) -> timedelta:
    """How long ESI asked for: Retry-After on a 429, the error-limit reset on a 420."""
    stated = headers.get("Retry-After") or headers.get("X-Esi-Error-Limit-Reset") or ""
    if re.fullmatch(r"\d{1,6}", stated):
        return timedelta(seconds=int(stated))
    try:
        until = parsedate_to_datetime(stated)
    except ValueError:
        return DEFAULT_RATE_LIMIT_WAIT
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return max(until - now, timedelta(0))


class Crawler:
    """Fetches one scope's systems and stargates, a few at a time.

    ESI's word is final: the first rate limit, or any answer other than success or a
    passing server fault, ends the crawl. The caller reruns it later against the same
    checkpoint.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        checkpoint: Checkpoint,
        *,
        concurrency: int,
        now: Callable[[], datetime],
        report: Callable[[str], None],
    ):
        self._client = client
        self._checkpoint = checkpoint
        self._concurrency = concurrency
        self._now = now
        self._report = report

    async def crawl(self, scope: Scope) -> list[SolarSystem]:
        known = self._checkpoint
        if known.resume_at is not None and self._now() < known.resume_at:
            raise CrawlStopped(
                f"ESI asked for no requests until {known.resume_at:%Y-%m-%d %H:%M:%S} UTC."
            )
        if known.system_ids is None:
            known.record(record="system_ids", ids=await self._fetch_system_ids(scope))
        await self._fetch_missing(
            "systems", known.system_ids, known.systems, self._fetch_system
        )
        stargate_ids = [gate for _, gates in known.systems.values() for gate in gates]
        await self._fetch_missing(
            "stargates", stargate_ids, known.stargates, self._fetch_stargate
        )
        return self._assemble(scope)

    def _assemble(self, scope: Scope) -> list[SolarSystem]:
        """Join systems to their neighbours through the stargates between them.

        A partial crawl has no rows for the systems just outside it, so links to those are
        dropped. A full crawl drops nothing: a link to a missing system is a fault for the
        writer to refuse.
        """
        known = self._checkpoint
        systems = []
        for system_id, (security_status, stargates) in known.systems.items():
            neighbours = frozenset(known.stargates[gate] for gate in stargates)
            if not scope.complete:
                neighbours &= known.systems.keys()
            systems.append(SolarSystem(system_id, security_status, neighbours))
        return systems

    async def _fetch_system_ids(self, scope: Scope) -> list[int]:
        if scope.complete:
            return sorted(await self._get("/v1/universe/systems/"))
        constellation = await self._get(
            f"/v1/universe/constellations/{scope.constellation_id}/"
        )
        return sorted(constellation["systems"])

    async def _fetch_system(self, system_id: int) -> None:
        payload = await self._get(f"/v4/universe/systems/{system_id}/")
        self._checkpoint.record(
            record="system",
            id=system_id,
            security_status=payload["security_status"],
            # ESI omits the key for a system with no stargates (pitfall ESI-3).
            stargates=payload.get("stargates", []),
        )

    async def _fetch_stargate(self, stargate_id: int) -> None:
        payload = await self._get(f"/v1/universe/stargates/{stargate_id}/")
        self._checkpoint.record(
            record="stargate",
            id=stargate_id,
            destination_system_id=payload["destination"]["system_id"],
        )

    async def _fetch_missing(
        self,
        kind: str,
        wanted: Iterable[int],
        already: dict,
        fetch: Callable[[int], Awaitable[None]],
    ) -> None:
        missing = sorted(set(wanted) - already.keys())
        self._report(f"{kind}: {len(missing)} to fetch, {len(already)} already known")
        # One iterator shared by every worker is the queue, and the number of workers is
        # the concurrency limit.
        queue = enumerate(missing, start=1)

        async def worker() -> None:
            for position, item in queue:
                await fetch(item)
                if position % PROGRESS_EVERY == 0:
                    self._report(f"{kind}: {position} of {len(missing)}")

        try:
            # The group cancels the other workers as soon as one raises.
            async with asyncio.TaskGroup() as workers:
                for _ in range(self._concurrency):
                    workers.create_task(worker())
        except ExceptionGroup as failures:
            raise failures.exceptions[0] from failures

    async def _get(self, path: str):
        fault: Optional[_PassingFault] = None
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return await self._get_once(path)
            except _PassingFault as exc:
                fault = exc
            if attempt < ATTEMPTS:
                await _sleep(2.0 ** (attempt - 1))
        raise CrawlStopped(
            f"{path} failed {ATTEMPTS} times, last with {fault}. Rerun to continue."
        )

    async def _get_once(self, path: str):
        try:
            response = await self._client.get(path)
        except httpx.TransportError as exc:
            raise _PassingFault(repr(exc)) from exc
        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise _PassingFault("a body that is not JSON") from exc
        if status in RATE_LIMIT_STATUSES:
            raise self._stopped_by_rate_limit(response)
        if status >= 500:
            raise _PassingFault(f"HTTP {status}")
        if status == 404:
            raise CrawlStopped(
                f"ESI has no {path} at compatibility date {COMPATIBILITY_DATE}. CCP "
                "removed these routes from 2026-11-19 on, and may have withdrawn them from "
                "older dates since. The successor is the Static Data Export: see "
                "src/fastapi_app/data/README.md."
            )
        raise CrawlStopped(f"ESI answered HTTP {status} for {path}.")

    def _stopped_by_rate_limit(self, response: httpx.Response) -> CrawlStopped:
        """Record when ESI will take requests again, so a rerun before then is refused."""
        now = self._now()
        resume_at = now + _rate_limit_wait(response.headers, now)
        self._checkpoint.record(record="rate_limited", resume_at=resume_at.isoformat())
        return CrawlStopped(
            f"ESI rate-limited the crawl (HTTP {response.status_code}). "
            f"Rerun after {resume_at:%Y-%m-%d %H:%M:%S} UTC to continue."
        )


async def crawl_solar_systems(
    scope: Scope,
    checkpoint: Checkpoint,
    *,
    user_agent: str,
    concurrency: int,
    now: Callable[[], datetime],
    report: Callable[[str], None],
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> list[SolarSystem]:
    """Crawl `scope`, continuing from whatever `checkpoint` already holds."""
    async with httpx.AsyncClient(
        base_url=ESI_ROOT,
        headers={"User-Agent": user_agent, "X-Compatibility-Date": COMPATIBILITY_DATE},
        timeout=TIMEOUT_SECONDS,
        transport=transport,
    ) as client:
        crawler = Crawler(
            client, checkpoint, concurrency=concurrency, now=now, report=report
        )
        return await crawler.crawl(scope)
