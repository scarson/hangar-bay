# ABOUTME: Deadline: a fixed point in time by which a piece of work must stop.
# ABOUTME: Shared by every call a user request or an ingestion run makes to ESI.
from dataclasses import dataclass
from time import monotonic


@dataclass(frozen=True)
class Deadline:
    """A moment on the monotonic clock, which a change of the system time cannot move."""

    expires_at: float

    @classmethod
    def after(cls, seconds: float) -> "Deadline":
        return cls(monotonic() + seconds)

    def remaining(self) -> float:
        """Seconds left, never negative."""
        return max(0.0, self.expires_at - monotonic())

    def earlier_by(self, seconds: float) -> "Deadline":
        """A deadline that falls this much sooner, keeping the difference for later work."""
        return Deadline(self.expires_at - seconds)
