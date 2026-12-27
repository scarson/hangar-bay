# ABOUTME: Waits until database connections are blocked on a lock, so lock tests need no sleeps.
# ABOUTME: Use with committed_sessions: the savepoint fixture has only one connection.
import asyncio

from sqlalchemy import text


async def wait_until_blocked(sessions, connections: int = 1) -> None:
    """Return once at least this many connections are waiting for a lock."""
    async with sessions() as db:
        for _ in range(500):
            waiting = await db.scalar(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type = 'Lock' AND datname = current_database()"
            ))
            await db.rollback()    # the view is frozen within a transaction
            if waiting >= connections:
                return
            await asyncio.sleep(0.01)
    raise AssertionError(f"fewer than {connections} connections are waiting for a lock")
