# ABOUTME: An in-memory Static Data Export serving a four-system universe through an httpx mock transport.
# ABOUTME: Tests edit its tables, index or responses to describe an export that has gone wrong.
import gzip
import json

import httpx

HUB, GATE_TOWN, DEAD_END, WORMHOLE = 30000001, 30000002, 30000003, 31000001
RELEASE = "20261217T111834Z"
BUILD = 3857798
ROOT = "https://sde.evetech.net"
INDEX_PATH = "/tranquility/latest/"
SYSTEMS_PATH = f"/tranquility/{RELEASE}/mapSolarSystems.jsonl"
STARGATES_PATH = f"/tranquility/{RELEASE}/mapStargates.jsonl"
# What the addresses above redirect to: content named by the version the index gives it.
SYSTEMS_CONTENT_PATH = "/blobs/c960.jsonl"
STARGATES_CONTENT_PATH = "/blobs/e9d5.jsonl"


def _system(system_id: int, security: float, stargate_ids: list[int]) -> dict:
    return {
        "solarSystemID": system_id,
        "name": {"en": f"System {system_id}", "ja": "ジタ"},
        "securityStatus": security,
        "stargateIDs": stargate_ids,
    }


def _stargate(stargate_id: int, system_id: int, to: tuple[int, int]) -> dict:
    return {
        "stargateID": stargate_id,
        "destination": {"solarSystemID": to[0], "stargateID": to[1]},
        "solarSystemID": system_id,
        "typeID": 16,
    }


def packed_lines(records: list) -> bytes:
    lines = [json.dumps(record, ensure_ascii=False) + "\n" for record in records]
    return gzip.compress("".join(lines).encode("utf-8"))


def gzipped(body: bytes) -> httpx.Response:
    """A streamed answer, as the real one is, so that the reader sees the packed bytes."""
    return httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(body)
    )


class FakeSDE:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.systems = [
            _system(HUB, 0.9459, [50000001]),
            _system(GATE_TOWN, 0.420965, [50000002, 50000003]),
            _system(DEAD_END, -1, [50000004]),
            _system(WORMHOLE, -0.99, []),
        ]
        self.stargates = [
            _stargate(50000001, HUB, (GATE_TOWN, 50000002)),
            _stargate(50000002, GATE_TOWN, (HUB, 50000001)),
            _stargate(50000003, GATE_TOWN, (DEAD_END, 50000004)),
            _stargate(50000004, DEAD_END, (GATE_TOWN, 50000003)),
        ]
        self.index = {
            "release": RELEASE,
            "buildNumber": BUILD,
            "releaseDate": "2026-12-17T11:18:34Z",
            "tables": {
                "mapSolarSystems": {
                    "version": "c960",
                    "jsonl": {"url": ROOT + SYSTEMS_PATH},
                },
                "mapStargates": {
                    "version": "e9d5",
                    "jsonl": {"url": ROOT + STARGATES_PATH},
                },
            },
        }
        # path -> what to answer instead of the content above; an exception is raised
        self.answers: dict[str, httpx.Response | Exception] = {}

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.answers:
            answer = self.answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if path == INDEX_PATH:
            release_path = f"/tranquility/{RELEASE}/"
            return httpx.Response(302, headers={"Location": release_path})
        if path == f"/tranquility/{RELEASE}/":
            return httpx.Response(200, json=self.index)
        # A table's address redirects to its content, as the real one does.
        if path == SYSTEMS_PATH:
            return httpx.Response(302, headers={"Location": SYSTEMS_CONTENT_PATH})
        if path == STARGATES_PATH:
            return httpx.Response(302, headers={"Location": STARGATES_CONTENT_PATH})
        if path == SYSTEMS_CONTENT_PATH:
            return gzipped(packed_lines(self.systems))
        if path == STARGATES_CONTENT_PATH:
            return gzipped(packed_lines(self.stargates))
        return httpx.Response(404)
