# ABOUTME: Tests for Deadline, the point in time by which a piece of work must stop.
# ABOUTME: Covers counting down, never going negative, and keeping time back for later work.
import pytest

from fastapi_app.core.deadline import Deadline
from fastapi_app.tests.clock_double import Clock


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def test_remaining_counts_down_to_zero_and_stops_there(clock: Clock):
    deadline = Deadline.after(10)

    assert deadline.remaining() == 10
    clock.advance(4)
    assert deadline.remaining() == 6
    clock.advance(6)
    assert deadline.remaining() == 0
    clock.advance(100)
    assert deadline.remaining() == 0


def test_an_earlier_deadline_leaves_the_original_alone(clock: Clock):
    deadline = Deadline.after(100)

    earlier = deadline.earlier_by(30)

    assert (deadline.remaining(), earlier.remaining()) == (100, 70)
