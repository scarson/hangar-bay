# ABOUTME: A TCP proxy in front of the test database that can stop forwarding while a query runs.
# ABOUTME: It stands in for a frozen server, which never confirms that a query was cancelled.
import asyncio
from contextlib import asynccontextmanager

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from fastapi_app.tests.conftest import TEST_DATABASE_URL


class FreezingDatabase:
    """A proxy to the test database that forwards everything until it is frozen."""

    def __init__(self):
        self.url = make_url(TEST_DATABASE_URL)
        self.frozen = False
        self._writers: list[asyncio.StreamWriter] = []
        self._pumps: list[asyncio.Task] = []

    async def _pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        while data := await reader.read(65536):
            if self.frozen:
                await asyncio.Event().wait()
            writer.write(data)

    async def _connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ):
        db_reader, db_writer = await asyncio.open_connection(
            self.url.host, self.url.port
        )
        self._writers += [writer, db_writer]
        self._pumps += [
            asyncio.create_task(self._pump(reader, db_writer)),
            asyncio.create_task(self._pump(db_reader, writer)),
        ]

    @asynccontextmanager
    async def sessions(self):
        """A session factory whose connections all pass through the proxy."""
        server = await asyncio.start_server(self._connect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        engine = create_async_engine(self.url.set(host="127.0.0.1", port=port))
        tasks_before = asyncio.all_tasks()
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            for pump in self._pumps:
                pump.cancel()
            for writer in self._writers:
                writer.close()
            server.close()
            await engine.dispose()
            # Closing a connection that was dropped goes on waiting for the database. Left
            # alone, those tasks are reported as errors in whichever test runs later.
            left_over = asyncio.all_tasks() - tasks_before
            for task in left_over:
                task.cancel()
            await asyncio.gather(*left_over, return_exceptions=True)
