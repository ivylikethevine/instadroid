"""The pure helpers in shared/: captions as HTML, timestamps, short errors, search text and FreshRSS's
allowlist entry."""

from datetime import datetime

import pytest
from shared.allowlist import allow_entry
from shared.captions import caption_html
from shared.errors import short_error
from shared.search import MAX_SEARCH_WORDS, fts_query
from shared.timestamps import parse_iso


def test_caption_mentions_and_hashtags_become_links() -> None:
    html: str = caption_html("Dinner with @jane.doe and @bob_99. #foodie #2024 #année\nnext line")
    assert '<a href="https://www.instagram.com/jane.doe/">@jane.doe</a>' in html
    assert '<a href="https://www.instagram.com/bob_99/">@bob_99</a>.' in html  # full stop left outside
    assert '<a href="https://www.instagram.com/explore/tags/foodie/">#foodie</a>' in html
    assert "#2024" in html and "tags/2024" not in html  # all digits isn't a hashtag
    assert '<a href="https://www.instagram.com/explore/tags/ann%C3%A9e/">#année</a>' in html
    assert html.endswith("<br/>next line")


def test_caption_links_leave_emails_urls_and_entities_alone() -> None:
    html: str = caption_html("mail me@example.com, see example.com/#top, C# and it's <b>@x</b>")
    assert "me@example.com" in html and "instagram.com/example" not in html
    assert "tags/top" not in html and "tags/C" not in html
    assert "it&#x27;s" in html and "tags/x27" not in html  # an escaped quote is not a hashtag
    assert "&lt;b&gt;" in html and "<b>" not in html  # still escaped around a link
    assert '<a href="https://www.instagram.com/x/">@x</a>' in html
    too_long: str = "@" + "a" * 31
    assert caption_html(too_long) == too_long


def test_parse_iso_handles_naive_and_malformed_timestamps() -> None:
    assert parse_iso(None) is None
    assert parse_iso("") is None
    assert parse_iso("not-a-timestamp") is None
    assert parse_iso(1757325600) is None  # not text: malformed
    naive: datetime | None = parse_iso("2026-09-08T10:00:00")
    assert naive is not None and naive.tzinfo is not None  # naive input gets UTC attached
    aware: datetime | None = parse_iso("2026-09-08T10:00:00+00:00")
    assert aware is not None and aware.tzinfo is not None


def test_short_error_truncates_multiline_stack_traces() -> None:
    assert short_error("RuntimeError('simple')") == "RuntimeError('simple')"
    multiline: str = "LaunchUiAutomationError('boom', 'a huge\nmulti-line\njava stack trace')"
    result: str = short_error(multiline)
    assert "\n" not in result
    assert result.startswith("LaunchUiAutomationError")
    long_one_liner: str = "x" * 200
    assert short_error(long_one_liner) == "x" * 139 + "…"
    assert short_error(long_one_liner, 300) == long_one_liner
    assert short_error(long_one_liner + "\nmore", None) == long_one_liner
    assert short_error("") == ""


def test_fts_query_quotes_every_word_and_caps_their_number() -> None:
    assert fts_query('say "hi" NOT') == '"say"* """hi"""* "NOT"*'
    assert fts_query(" \t\x00 ") == ""
    assert fts_query(" ".join(["w"] * 100)).count('"w"*') == MAX_SEARCH_WORDS


@pytest.mark.parametrize(
    ("base", "entry"),
    [
        ("http://127.0.0.1:8000", "127.0.0.1:8000"),
        ("http://10.0.0.5", "10.0.0.5:80"),
        ("https://nas.lan", "nas.lan:443"),
        ("http://[fd00::1]:8000", "[fd00::1]:8000"),
        ("http://203.0.113.9:8000", "203.0.113.9:8000"),  # documentation range: not global
        ("http://8.8.8.8:8000", None),
    ],
)
def test_allow_entry_is_freshrss_s_host_and_port(base: str, entry: str | None) -> None:
    assert allow_entry(base) == entry
