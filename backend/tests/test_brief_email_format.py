"""The daily brief narrative is LLM output rendered with ``|safe`` in the email
template, so any raw HTML the model copied from a news page must come out
escaped. Only the tags our own markdown converters write may be live."""

from services.email_service import _format_brief_narrative_for_email

IMG = '<img src="https://tracker.example/p.gif">'
LINK = '<a href="https://evil.example/login">Log in</a>'


def _assert_no_live_attack_tags(out: str) -> None:
    assert "<img" not in out
    assert "<a " not in out
    assert "</a>" not in out


def test_plain_text_narrative_escapes_model_html():
    out = _format_brief_narrative_for_email(f"Markets rose. {IMG} {LINK}\n\n- item {LINK}")
    _assert_no_live_attack_tags(out)
    assert "&lt;img src=&quot;https://tracker.example/p.gif&quot;&gt;" in out
    assert "&lt;a href=&quot;https://evil.example/login&quot;&gt;" in out


def test_sectioned_narrative_escapes_model_html_in_text_list_and_table():
    narrative = "\n".join(
        [
            f"## Market Highlights {IMG}",
            f"Stocks moved. {LINK}",
            f"- watch this {IMG}",
            f"- and this {LINK}",
            "",
            "| Ticker | Note |",
            "|---|---|",
            f"| AAPL | {LINK} |",
            f"| MSFT | {IMG} |",
        ]
    )
    out = _format_brief_narrative_for_email(narrative)
    _assert_no_live_attack_tags(out)
    assert "&lt;a href=&quot;https://evil.example/login&quot;&gt;" in out
    assert "&lt;img src=" in out
    # Table cells are escaped exactly once, not twice.
    assert "&amp;lt;" not in out


def test_own_markdown_still_renders():
    narrative = "\n".join(
        [
            "## Key Signals",
            "Rates are **higher** today.",
            "- first point",
            "- second point",
            "",
            "| Ticker | Move |",
            "|---|---|",
            "| AAPL | +2% |",
        ]
    )
    out = _format_brief_narrative_for_email(narrative)
    assert "Key Signals" in out
    assert "<strong>higher</strong>" in out
    assert "<ul" in out and "<li" in out and "first point</li>" in out
    assert "<table" in out and "<th" in out and ">AAPL</td>" in out and ">+2%</td>" in out


def test_plain_text_bold_and_list_still_render():
    out = _format_brief_narrative_for_email("Big **move** today.\n\n- one\n- two")
    assert "<strong>move</strong>" in out
    assert "<ul" in out and "one</li>" in out


def test_special_characters_escaped_once():
    out = _format_brief_narrative_for_email("5 < 6 and AT&T")
    assert "5 &lt; 6 and AT&amp;T" in out
    assert "&amp;lt;" not in out and "&amp;amp;" not in out

    out = _format_brief_narrative_for_email("## Risks\n5 < 6 and AT&T\n| A | B |\n|---|---|\n| AT&T | 5 < 6 |")
    assert "5 &lt; 6 and AT&amp;T" in out
    assert ">AT&amp;T</td>" in out and ">5 &lt; 6</td>" in out
    assert "&amp;lt;" not in out and "&amp;amp;" not in out
