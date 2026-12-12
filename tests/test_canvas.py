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


def test_create_canvas_clamps_oversized_markdown_and_title():
    import asyncio
    from unittest.mock import AsyncMock

    from bot import slack_canvas

    captured = {}

    class Client:
        async def canvases_create(self, **kwargs):
            captured.update(kwargs)
            return {"canvas_id": "F123"}

    async def run():
        big = "x" * (slack_canvas.MAX_CANVAS_MARKDOWN + 5000)
        out = await slack_canvas.create_canvas(
            Client(), title="t" * 500, markdown=big, mode="standalone"
        )
        assert out["id"] == "F123"
        assert len(captured["title"]) == 255
        body = captured["document_content"]["markdown"]
        assert len(body) == slack_canvas.MAX_CANVAS_MARKDOWN
        assert body.endswith("…")

    asyncio.run(run())


def test_edit_canvas_rejects_oversized_changes():
    import asyncio
    from unittest.mock import AsyncMock

    import pytest

    from bot import slack_canvas

    async def run():
        with pytest.raises(slack_canvas.CanvasError, match="too large"):
            await slack_canvas.edit_canvas(
                AsyncMock(), "F1", [{"markdown": "x" * (slack_canvas.MAX_CANVAS_MARKDOWN + 10)}]
            )

    asyncio.run(run())


def test_canvas_create_and_edit_disarm_broadcast_mentions():
    import asyncio
    from unittest.mock import AsyncMock

    from bot import slack_canvas

    async def main():
        client = AsyncMock()
        client.canvases_create.return_value = {"canvas_id": "F1"}
        await slack_canvas.create_canvas(
            client, title="t", markdown="hello <!channel> and <!here>"
        )
        body = client.canvases_create.await_args.kwargs["document_content"]["markdown"]
        assert "<!channel>" not in body and "<!here>" not in body
        assert "@channel" in body and "@here" in body

        client.canvases_edit.reset_mock()
        await slack_canvas.edit_canvas(
            client,
            "F1",
            [
                {
                    "type": "replace",
                    "document_content": {"type": "markdown", "markdown": "ping <!everyone>"},
                }
            ],
        )
        changes = client.canvases_edit.await_args.kwargs["changes"]
        md = changes[0]["document_content"]["markdown"]
        assert "<!everyone>" not in md and "@everyone" in md

    asyncio.run(main())
