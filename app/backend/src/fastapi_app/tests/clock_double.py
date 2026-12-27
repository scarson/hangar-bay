# ABOUTME: A hand-moved clock for code that measures time through core/deadline.py.
# ABOUTME: Only Deadline reads it; the event loop keeps real time, so timeouts still fire.
import pytest


class Clock:
    """Monotonic seconds that pass only when a test says so."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.now = 1000.0
        monkeypatch.setattr("fastapi_app.core.deadline.monotonic", lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds


class StandingStill:
    """An asyncio.sleep that returns at once and moves no clock, so its caller must wait again.

    It fails after `limit` sleeps. Code that waits without limit would otherwise never return
    to the event loop, where a timeout could end it.
    """

    def __init__(self, limit: int = 10):
        self.limit = limit
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)
        if len(self.slept) > self.limit:
            raise AssertionError(f"still waiting after {self.limit} sleeps")
