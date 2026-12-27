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
