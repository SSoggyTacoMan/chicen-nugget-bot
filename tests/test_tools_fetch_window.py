from bot.ai.tools import FETCH_WINDOW, MAX_TOOL_RESULT, window_page_text


def test_short_page_is_returned_untouched():
    assert window_page_text("hello world") == "hello world"


def test_long_page_reports_total_and_next_offset():
    page = "a" * 20_000
    first = window_page_text(page)
    assert len(first) <= MAX_TOOL_RESULT
    assert f"of {len(page)}" in first
    assert f"offset={FETCH_WINDOW}" in first
    last = window_page_text(page, offset=18_000)
    assert "end of page" in last


def test_find_jumps_past_the_first_window():
    page = "privacy " * 5000 + "the SOLE DISCRETION clause" + " x" * 3000
    out = window_page_text(page, find="sole discretion")
    assert "SOLE DISCRETION" in out
    assert len(out) <= MAX_TOOL_RESULT
    assert "matches for" in out


def test_find_without_match_says_so():
    assert "no match" in window_page_text("abc " * 100, find="zzz")


def test_find_merges_adjacent_hits_and_stays_under_the_clip():
    page = ("filler " * 50 + "needle ") * 40
    out = window_page_text(page, find="needle")
    assert len(out) <= MAX_TOOL_RESULT
