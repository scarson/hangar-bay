# ABOUTME: Raw local socket servers, plus an httpx transport that reroutes discord.com to one of them.
# ABOUTME: For tests where real httpx behaviour (redirects, timeouts, logging) is the subject; never leaves the host.
import asyncio
from contextlib import asynccontextmanager
from typing import Awaitable, Callable, Optional

import httpx

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class LocalServer:
    def __init__(self) -> None:
        self.port = 0
        self.requests: list[bytes] = []    # head of every request received, in order

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@asynccontextmanager
async def local_server(handler: Handler):
    """Serve `handler` once per connection, after the request head and body have been read."""
    server = LocalServer()
    connections: set[asyncio.Task] = set()

    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.add(asyncio.current_task())
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            server.requests.append(head)
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    await reader.readexactly(int(line.split(b":")[1]))
            await handler(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass    # the client hung up, or the test is over
        finally:
            writer.close()

    listener = await asyncio.start_server(on_connect, "127.0.0.1", 0)
    server.port = listener.sockets[0].getsockname()[1]
    try:
        yield server
    finally:
        listener.close()
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)


def respond(status_line: str, *headers: str, body: bytes = b"") -> Handler:
    """A handler that sends one complete response."""

    async def handler(_reader, writer: asyncio.StreamWriter) -> None:
        lines = [f"HTTP/1.1 {status_line}", f"Content-Length: {len(body)}", *headers]
        writer.write("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
        await writer.drain()

    return handler


class RerouteDiscordTransport(httpx.AsyncBaseTransport):
    """Real httpx networking, with https://discord.com/... delivered to a local server.

    The path and query are kept, so everything httpx itself logs or raises still carries the
    token. Requests to any other non-local host are refused.
    """

    def __init__(self, server: Optional[LocalServer]) -> None:
        self._server = server
        self._inner = httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "discord.com":
            port = self._server.port if self._server else 1    # port 1: connection refused
            url = url.copy_with(scheme="http", host="127.0.0.1", port=port)
        assert url.host == "127.0.0.1", "a test tried to leave this machine"
        rerouted = httpx.Request(
            request.method, url, headers=request.headers, stream=request.stream,
            extensions=request.extensions,
        )
        return await self._inner.handle_async_request(rerouted)

    async def aclose(self) -> None:
        await self._inner.aclose()
