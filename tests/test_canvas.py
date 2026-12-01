from bot.slack_canvas import canvas_text, parse_faq_html


def test_canvas_text_strips_markup():
    text = canvas_text("<h1>Help</h1><p>Hello <b>world</b></p><script>ignore</script>")
    assert "Help" in text
    assert "Hello world" in text
    assert "ignore" not in text


def test_parse_faq_bullets():
    html = """
    <ul>
      <li id="q1">How do I verify?<ul><li>Use Hack Club Auth.</li></ul></li>
      <li id="q2">Where is the CDN?<ul><li>DM nora.</li></ul></li>
    </ul>
    """
    entries = parse_faq_html(html)
    assert [entry["question"] for entry in entries] == [
        "How do I verify?",
        "Where is the CDN?",
    ]
    assert entries[0]["section_id"] == "q1"
    assert "Hack Club Auth" in entries[0]["answer"]


def test_parse_faq_headings():
    html = """
    <h1 id="a">What is Hackatime?</h1>
    <p>It tracks coding time.</p>
    <h2 id="b">How do I join?</h2>
    <p>Ask in the help channel.</p>
    """
    entries = parse_faq_html(html)
    assert len(entries) == 2
    assert entries[0]["question"] == "What is Hackatime?"
    assert "tracks coding time" in entries[0]["answer"]
    assert entries[1]["question"] == "How do I join?"


def test_parse_faq_ignores_incomplete_pairs():
    assert parse_faq_html("<ul><li>Question only</li></ul>") == []
