# ABOUTME: Tests the crawl end to end through its command line, against an in-memory ESI.
# ABOUTME: Covers identity, scope, stopping when ESI asks, resuming, and what gets written.
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from route_graph import esi_source, generate
from route_graph.tests.fake_esi import (
    CONSTELLATION,
    DEAD_END,
    FULL_CRAWL_REQUESTS,
    GATE_TOWN,
    HUB,
    WORMHOLE,
    FakeESI,
    stargate_path,
    system_path,
)

FULL_MAP = (
    "system_id\tsecurity_status\tneighbour_ids\n"
    f"{HUB}\t0.9459\t{GATE_TOWN}\n"
    f"{GATE_TOWN}\t0.4209\t{HUB} {DEAD_END}\n"
    f"{DEAD_END}\t-0.25\t{GATE_TOWN}\n"
    f"{WORMHOLE}\t-0.99\t\n"
)


class Crawl:
    """One output directory and one fake ESI, run as many times as a test needs."""

    def __init__(self, directory, monkeypatch):
        self.esi = FakeESI()
        self.output = directory / "solar_systems.tsv"
        self.checkpoint = directory / "checkpoint.jsonl"
        self.now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
        self.environ = {"ESI_USER_AGENT": "crawl-test/1.0"}
        self.slept: list[float] = []

        async def sleep(seconds):
            self.slept.append(seconds)

        monkeypatch.setattr(esi_source, "_sleep", sleep)

    def run(self, *args) -> int:
        return generate.main(
            [
                *(args or ["--all"]),
                "--output",
                str(self.output),
                "--checkpoint",
                str(self.checkpoint),
            ],
            environ=self.environ,
            transport=self.esi.transport,
            now=lambda: self.now,
        )

    def provenance(self) -> dict:
        return json.loads(self.output.with_suffix(".provenance.json").read_text())


@pytest.fixture
def crawl(tmp_path, monkeypatch) -> Crawl:
    return Crawl(tmp_path, monkeypatch)


# --- A finished crawl ---


def test_a_full_crawl_writes_the_map_and_its_provenance(crawl):
    assert crawl.run("--all") == 0

    assert crawl.output.read_text() == FULL_MAP
    provenance = crawl.provenance()
    assert provenance["source"] == "ESI (https://esi.evetech.net)"
    assert provenance["source_version"] == "X-Compatibility-Date 2026-07-21"
    assert (provenance["scope"], provenance["complete"]) == ("all", True)
    assert provenance["generated_at"] == "2026-12-22T12:00:00+00:00"
    assert (provenance["system_count"], provenance["link_count"]) == (4, 2)
    assert len(crawl.esi.requests) == FULL_CRAWL_REQUESTS
    assert not crawl.checkpoint.exists(), "a finished crawl leaves nothing to resume"


def test_every_request_identifies_the_caller_and_pins_the_date(crawl):
    crawl.run()
    sent = {
        (request.headers["User-Agent"], request.headers["X-Compatibility-Date"])
        for request in crawl.esi.requests
    }
    assert sent == {("crawl-test/1.0", "2026-07-21")}


@pytest.mark.parametrize("concurrency", ["1", "10"])
def test_the_map_does_not_depend_on_the_order_answers_arrive(crawl, concurrency):
    assert crawl.run("--all", "--concurrency", concurrency) == 0
    assert crawl.output.read_text() == FULL_MAP


# --- Refusing to start ---


@pytest.mark.parametrize(
    "environ", [{}, {"ESI_USER_AGENT": ""}, {"ESI_USER_AGENT": "  "}]
)
def test_without_a_user_agent_nothing_is_requested(crawl, capsys, environ):
    crawl.environ = environ
    with pytest.raises(SystemExit) as stopped:
        crawl.run()
    assert stopped.value.code == 2
    assert "ESI_USER_AGENT" in capsys.readouterr().err
    assert crawl.esi.requests == []


def test_the_scope_must_be_stated(crawl, capsys):
    with pytest.raises(SystemExit):
        crawl.run("--concurrency", "2")
    assert "--all" in capsys.readouterr().err
    assert crawl.esi.requests == []


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--output", str(generate.COMMITTED_FILE)],
        ["--output", str(generate.COMMITTED_FILE.parent / "other.tsv")],
    ],
)
def test_a_partial_map_cannot_be_written_into_the_application(crawl, capsys, args):
    with pytest.raises(SystemExit):
        generate.main(
            ["--constellation", str(CONSTELLATION), *args],
            environ=crawl.environ,
            transport=crawl.esi.transport,
        )
    assert "--output" in capsys.readouterr().err
    assert crawl.esi.requests == []


def test_an_output_directory_that_does_not_exist_is_caught_before_crawling(
    crawl, capsys
):
    crawl.output = crawl.output.parent / "missing" / "solar_systems.tsv"
    with pytest.raises(SystemExit):
        crawl.run()
    assert "missing" in capsys.readouterr().err
    assert crawl.esi.requests == []


# --- One constellation ---


def test_a_constellation_crawl_drops_links_that_leave_it_and_says_it_is_partial(crawl):
    assert crawl.run("--constellation", str(CONSTELLATION)) == 0

    assert crawl.output.read_text().splitlines()[1:] == [
        f"{HUB}\t0.9459\t{GATE_TOWN}",
        f"{GATE_TOWN}\t0.4209\t{HUB}",
    ]
    provenance = crawl.provenance()
    assert provenance["scope"] == f"constellation {CONSTELLATION}"
    assert provenance["complete"] is False
    assert system_path(DEAD_END) not in crawl.esi.paths


# --- Stopping when ESI asks ---


@pytest.mark.parametrize(
    "status, headers, wait",
    [
        (429, {"Retry-After": "900"}, 900),
        # 420 is ESI's error limit. It carries its own header, and no Retry-After.
        (420, {"X-Esi-Error-Limit-Reset": "37"}, 37),
        (429, {"Retry-After": "Tue, 22 Dec 2026 12:05:00 GMT"}, 300),
        (429, {}, 60),
        (429, {"Retry-After": "soon"}, 60),
        (429, {"Retry-After": "-5"}, 60),
    ],
)
def test_a_rate_limit_stops_the_crawl_until_the_time_esi_gives(
    crawl, capsys, status, headers, wait
):
    limited = system_path(sorted((HUB, GATE_TOWN, DEAD_END, WORMHOLE))[1])
    crawl.esi.scripted[limited] = [httpx.Response(status, headers=headers)]

    assert crawl.run("--all", "--concurrency", "1") == 1
    asked = len(crawl.esi.requests)
    assert crawl.esi.paths[-1] == limited, "nothing may be requested after the limit"
    assert not crawl.output.exists()
    resume_at = crawl.now + timedelta(seconds=wait)
    assert f"{resume_at:%Y-%m-%d %H:%M:%S} UTC" in capsys.readouterr().err

    crawl.now = resume_at - timedelta(seconds=1)
    assert crawl.run() == 1
    assert len(crawl.esi.requests) == asked, "a rerun before then must not call ESI"

    crawl.now = resume_at
    assert crawl.run() == 0
    assert crawl.output.read_text() == FULL_MAP


def test_a_rate_limit_stops_the_other_workers_too(crawl):
    """With every worker busy, the limit must stop the ones that did not receive it."""
    for system in (HUB, GATE_TOWN, DEAD_END, WORMHOLE):
        crawl.esi.scripted[system_path(system)] = [
            httpx.Response(429, headers={"Retry-After": "60"})
        ]
    assert crawl.run("--all", "--concurrency", "2") == 1
    assert len(crawl.esi.requests) <= 1 + 2, "the index, then at most one per worker"


# --- Resuming ---


def test_a_resumed_crawl_asks_only_for_what_is_missing(crawl):
    crawl.esi.scripted[stargate_path(50000003)] = [httpx.Response(403)]
    assert crawl.run("--all", "--concurrency", "1") == 1
    first = list(crawl.esi.paths)
    crawl.esi.requests.clear()

    assert crawl.run() == 0

    assert sorted(crawl.esi.paths) == [stargate_path(50000003), stargate_path(50000004)]
    assert len(first) + 1 == FULL_CRAWL_REQUESTS
    assert crawl.output.read_text() == FULL_MAP


def test_a_checkpoint_cut_off_mid_line_loses_only_that_line(crawl):
    crawl.esi.scripted[stargate_path(50000004)] = [httpx.Response(403)]
    assert crawl.run("--all", "--concurrency", "1") == 1
    whole = crawl.checkpoint.read_bytes()
    crawl.checkpoint.write_bytes(whole[:-5])
    crawl.esi.requests.clear()

    # Stopped once more, so the line appended after the repair is read back as well.
    crawl.esi.scripted[stargate_path(50000004)] = [httpx.Response(403)]
    assert crawl.run("--all", "--concurrency", "1") == 1
    assert crawl.run() == 0

    assert crawl.esi.paths == [
        stargate_path(50000003),
        stargate_path(50000004),
        stargate_path(50000004),
    ]
    assert crawl.output.read_text() == FULL_MAP


@pytest.mark.parametrize(
    "content", [b"not json\n", b'{"record": "system"}\n', b"[]\n", b"some other file"]
)
def test_a_checkpoint_that_is_not_one_is_refused(crawl, capsys, content):
    crawl.checkpoint.write_bytes(content)
    assert crawl.run() == 1
    assert "checkpoint" in capsys.readouterr().err
    assert crawl.esi.requests == []
    assert crawl.checkpoint.read_bytes() == content


def test_a_checkpoint_from_another_crawl_is_refused(crawl, capsys):
    crawl.esi.scripted[system_path(HUB)] = [httpx.Response(403)]
    assert crawl.run("--constellation", str(CONSTELLATION)) == 1
    crawl.esi.requests.clear()

    assert crawl.run("--all") == 1

    assert f"constellation {CONSTELLATION}" in capsys.readouterr().err
    assert crawl.esi.requests == []


# --- Errors ---


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(502),
        httpx.Response(200, content=b'{"system_id": 3000'),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
    ],
)
def test_a_passing_fault_is_retried_after_a_pause(crawl, failure):
    crawl.esi.scripted[system_path(HUB)] = [failure, failure]
    assert crawl.run() == 0
    assert crawl.esi.paths.count(system_path(HUB)) == 3
    assert crawl.slept == [1.0, 2.0]


def test_a_lasting_fault_stops_the_crawl_and_writes_nothing(crawl, capsys):
    crawl.esi.scripted[system_path(HUB)] = [httpx.Response(502)] * 3
    assert crawl.run() == 1
    assert crawl.esi.paths.count(system_path(HUB)) == 3
    assert "502" in capsys.readouterr().err
    assert not crawl.output.exists()


def test_a_removed_route_says_what_happened_and_is_not_retried(crawl, capsys):
    crawl.esi.scripted["/v1/universe/systems/"] = [httpx.Response(404)]
    assert crawl.run() == 1
    assert len(crawl.esi.requests) == 1
    assert "Static Data Export" in capsys.readouterr().err


def test_a_map_whose_links_do_not_pair_up_is_not_written(crawl, capsys):
    crawl.esi.scripted[stargate_path(50000004)] = [
        httpx.Response(200, json={"destination": {"system_id": HUB}})
    ]
    assert crawl.run() == 1
    assert "do not lead back" in capsys.readouterr().err
    assert not crawl.output.exists()
