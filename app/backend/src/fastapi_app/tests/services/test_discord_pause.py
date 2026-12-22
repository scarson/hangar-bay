# ABOUTME: Tests for the shared Discord pause: what starts one, what does not, and when it ends.
# ABOUTME: One broken webhook must never pause delivery for everyone.
from fastapi_app.services.discord_pause import DiscordPause


class _Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def test_three_different_failing_webhooks_pause_for_five_minutes():
    clock = _Clock()
    pause = DiscordPause(clock)
    for webhook_id in (1, 2):
        pause.record_failure(webhook_id)
        assert not pause.is_active()
    pause.record_failure(3)
    assert pause.is_active()
    clock.now += 299
    assert pause.is_active()
    clock.now += 1
    assert not pause.is_active()


def test_one_webhook_failing_repeatedly_does_not_pause():
    pause = DiscordPause(_Clock())
    for _ in range(10):
        pause.record_failure(1)
    assert not pause.is_active()


def test_an_answer_from_discord_breaks_the_run():
    pause = DiscordPause(_Clock())
    pause.record_failure(1)
    pause.record_failure(2)
    pause.record_answer()
    pause.record_failure(3)
    assert not pause.is_active()


def test_after_a_pause_it_takes_three_more_failures():
    clock = _Clock()
    pause = DiscordPause(clock)
    for webhook_id in (1, 2, 3):
        pause.record_failure(webhook_id)
    clock.now += 300
    pause.record_failure(4)
    assert not pause.is_active()


def test_a_shorter_pause_does_not_cut_a_longer_one_short():
    clock = _Clock()
    pause = DiscordPause(clock)
    pause.pause_for(600)
    pause.pause_for(1)
    clock.now += 599
    assert pause.is_active()
