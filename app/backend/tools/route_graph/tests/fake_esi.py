# ABOUTME: An in-memory ESI serving a four-system universe through an httpx mock transport.
# ABOUTME: Records every request, and can be told how to answer a path instead.
import httpx

HUB, GATE_TOWN, DEAD_END, WORMHOLE = 30000001, 30000002, 30000003, 31000001
CONSTELLATION = 20000001

# system -> (security, {stargate id: destination system})
UNIVERSE = {
    HUB: (0.9459, {50000001: GATE_TOWN}),
    GATE_TOWN: (0.4209, {50000002: HUB, 50000003: DEAD_END}),
    DEAD_END: (-0.25, {50000004: GATE_TOWN}),
    WORMHOLE: (-0.99, {}),
}
# Everything `--all` asks for: the index, each system, each stargate.
FULL_CRAWL_REQUESTS = 1 + 4 + 4


class FakeESI:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        # path -> list of responses (or exceptions) to give before answering normally
        self.scripted: dict[str, list] = {}

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.scripted.get(path):
            scripted = self.scripted[path].pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        return httpx.Response(200, json=self._payload(path))

    def _payload(self, path: str):
        if path == "/v1/universe/systems/":
            return list(reversed(UNIVERSE))
        kind, wanted = path.strip("/").split("/")[-2:]
        if kind == "constellations":
            return {"constellation_id": int(wanted), "systems": [HUB, GATE_TOWN]}
        if kind == "systems":
            security, stargates = UNIVERSE[int(wanted)]
            payload = {"system_id": int(wanted), "security_status": security}
            # ESI omits the key for a system with no stargates (pitfall ESI-3).
            return {**payload, "stargates": list(stargates)} if stargates else payload
        destinations = {
            g: to for _, gates in UNIVERSE.values() for g, to in gates.items()
        }
        return {
            "stargate_id": int(wanted),
            "destination": {"stargate_id": 0, "system_id": destinations[int(wanted)]},
        }


def system_path(system_id: int) -> str:
    return f"/v4/universe/systems/{system_id}/"


def stargate_path(stargate_id: int) -> str:
    return f"/v1/universe/stargates/{stargate_id}/"
