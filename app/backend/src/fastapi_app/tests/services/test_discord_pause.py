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


def test_one_refused_webhook_is_that_webhooks_fault():
    pause = DiscordPause(_Clock())
    for _ in range(10):
        pause.record_refusal(1)
    assert not pause.refusals_look_like_our_fault()
    assert not pause.is_active()


def test_refusals_of_different_webhooks_are_our_fault_and_three_pause():
    clock = _Clock()
    pause = DiscordPause(clock)
    pause.record_refusal(1)
    pause.record_refusal(2)
    assert pause.refusals_look_like_our_fault()
    assert not pause.is_active()
    pause.record_refusal(3)
    assert pause.is_active()

    # Until something is accepted, one refusal per pause is enough to pause again.
    clock.now += 300
    assert not pause.is_active()
    pause.record_refusal(1)
    assert pause.is_active()
    assert pause.refusals_look_like_our_fault()


def test_only_an_accepted_message_clears_the_refusals():
    pause = DiscordPause(_Clock())
    pause.record_refusal(1)
    pause.record_answer()
    pause.record_refusal(2)
    assert pause.refusals_look_like_our_fault()
    pause.record_accepted()
    pause.record_refusal(3)
    assert not pause.refusals_look_like_our_fault()


def test_accepted_messages_and_refusals_break_a_run_of_failures():
    for answered in (DiscordPause.record_accepted, lambda pause: pause.record_refusal(9)):
        pause = DiscordPause(_Clock())
        pause.record_failure(1)
        pause.record_failure(2)
        answered(pause)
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
