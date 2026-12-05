from __future__ import annotations

from bot.features.followup import is_direct_followup, looks_like_followup


def test_answer_to_our_question_counts_without_a_question_mark():
    # boi asked "tell me and i'll redo it", so a correction is the follow-up.
    text = "one nitro pass was 1400 for 3 days not 2800 for 3 days"
    assert is_direct_followup(text=text, bot_last=True, humans=1)
    assert looks_like_followup(text=text, bot_last=True, humans=1)


def test_statement_after_us_in_a_busy_thread_stays_quiet():
    text = "one nitro pass was 1400 for 3 days not 2800 for 3 days"
    assert not is_direct_followup(text=text, bot_last=True, humans=3)
    assert not looks_like_followup(text=text, bot_last=True, humans=3)


def test_mentioning_someone_else_is_not_a_followup():
    text = "<@U123> it was 1400 for 3 days not 2800"
    assert not is_direct_followup(text=text, bot_last=True, humans=1)


def test_question_still_counts_in_a_busy_thread():
    assert is_direct_followup(text="wait, what?", bot_last=True, humans=5)


def test_short_noise_after_us_stays_quiet():
    assert not is_direct_followup(text="lmfao", bot_last=True, humans=1)
    assert not is_direct_followup(text="same", bot_last=True, humans=1)


def test_not_our_turn_has_no_followup():
    assert not is_direct_followup(
        text="one nitro pass was 1400 for 3 days", bot_last=False, humans=1
    )
