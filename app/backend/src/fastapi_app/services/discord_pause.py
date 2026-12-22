# ABOUTME: In-memory switch that stops all Discord sends for a while after signs of a wider problem.
# ABOUTME: One instance lives on app.state, shared by the settings API and the delivery job.
import time
from typing import Callable

FAILING_WEBHOOKS_BEFORE_PAUSE = 3
FAILURE_PAUSE_SECONDS = 300


class DiscordPause:
    """Held in memory on purpose: after a restart, the worst case is a few more failed sends."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._until = clock()
        self._failing_webhook_ids: set[int] = set()
        self._refused_webhook_ids: set[int] = set()

    def is_active(self) -> bool:
        return self._clock() < self._until

    def pause_for(self, seconds: float) -> None:
        self._until = max(self._until, self._clock() + seconds)

    def record_failure(self, webhook_id: int) -> None:
        """Discord refused us or could not be reached. Only different webhooks add up, so that
        a single broken one cannot stop delivery for everyone."""
        self._failing_webhook_ids.add(webhook_id)
        if len(self._failing_webhook_ids) >= FAILING_WEBHOOKS_BEFORE_PAUSE:
            self._failing_webhook_ids.clear()
            self.pause_for(FAILURE_PAUSE_SECONDS)

    def record_answer(self) -> None:
        """Discord dealt with a request normally, whatever it said about that webhook."""
        self._failing_webhook_ids.clear()

    def record_accepted(self) -> None:
        """Discord accepted an alert message, so the messages we build are sound."""
        self._failing_webhook_ids.clear()
        self._refused_webhook_ids.clear()

    def record_refusal(self, webhook_id: int) -> None:
        """Discord refused the message itself.

        A pause does not clear these, unlike failures: while nothing is accepted, each pause is
        followed by one attempt, and another refusal starts the next pause. Every refused
        message costs its alerts, so trying faster would only lose more of them.
        """
        self.record_answer()
        self._refused_webhook_ids.add(webhook_id)
        if len(self._refused_webhook_ids) >= FAILING_WEBHOOKS_BEFORE_PAUSE:
            self.pause_for(FAILURE_PAUSE_SECONDS)

    def refusals_look_like_our_fault(self) -> bool:
        """More than one webhook was refused since a message was last accepted. The webhooks
        have nothing in common but our message, so none of them should be disabled for it.
        """
        return len(self._refused_webhook_ids) > 1
