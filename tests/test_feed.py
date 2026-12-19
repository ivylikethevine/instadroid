"""The subscription routes: /instagram.xml, /stories.xml, /users and /opml."""

import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.feedclient import (
    ACCOUNTS_TABLE,
    MEDIA_TABLE,
    POSTS_TABLE,
    POSTS_UPDATED_AT,
    STORIES_TABLE,
    etag_changes,
    feed_sql,
    make_app,
    opml_category,
    opml_urls,
    shared_app,
    write_image,
)
from tests.support import json_body


@pytest.fixture(scope="module")
def app(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    """The feed server over make_app's two posts, for the tests that only read it."""
    return shared_app(tmp_path_factory.mktemp("feed"))


def unescaped(body: str) -> str:
    """A feed's HTML content, as Atom escapes it, read as HTML."""
    return body.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')


def test_feed_lists_posts_with_permalinks_and_escaping(app: TestClient) -> None:
    r: Response = app.get("/instagram.xml")
    assert r.status_code == 200
    body: str = r.text
    assert 'href="https://www.instagram.com/p/ABC/"' in body
    assert 'href="https://www.instagram.com/other/"' in body  # fallback when no permalink
    assert "http://feed.test/media/ABC.jpg" in body
    assert "&lt;there&gt;" in body and "<there>" not in body
    assert "Anytown" in body
    assert body.index("someone") < body.index("other")  # posted_at order, not scrape order


def test_feed_entries_expose_both_posted_and_saved_dates_for_sorting(app: TestClient) -> None:
    body: str = app.get("/instagram.xml").text
    # Machine-sortable Atom fields (posted_at -> published, scraped_at -> updated)...
    assert "<published>2026-09-08T09:00:00+00:00</published>" in body
    assert "<updated>2026-09-08T08:00:00+00:00</updated>" in body
    # ...and spelled out in the human-readable content too, so sorting-by-eye works in any reader
    # that doesn't surface <published>/<updated>.
    assert "Posted 2 days ago (2026-09-08 09:00 UTC)" in body
    assert "saved 2026-09-08 08:00 UTC" in body


def test_feed_spells_times_out_in_the_tz_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body: str = make_app(tmp_path, monkeypatch, tz="America/Los_Angeles").get("/instagram.xml").text
    assert "Posted 2 days ago (2026-09-08 02:00 PDT)" in body
    assert "saved 2026-09-08 01:00 PDT" in body
    assert "<published>2026-09-08T09:00:00+00:00</published>" in body  # the instants stay as stored


def test_user_filter_and_users_endpoint(app: TestClient) -> None:
    assert json_body(app.get("/users")) == ["other", "someone"]
    body: str = app.get("/instagram.xml", params={"user": "other"}).text
    assert "other" in body and "someone" not in body


def test_limit_is_clamped(app: TestClient) -> None:
    r: Response = app.get("/instagram.xml", params={"limit": 999999})
    assert r.status_code == 200  # doesn't try to scan an unbounded result set


@pytest.mark.parametrize("path", ["/instagram.xml", "/opml"])
def test_conditional_get_returns_304_when_unchanged(app: TestClient, path: str) -> None:
    etag: str = app.get(path).headers["etag"]
    assert app.get(path, headers={"if-none-match": etag}).status_code == 304


def test_the_stories_feed_returns_304_when_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, STORIES_TABLE)
    etag: str = client.get("/stories.xml").headers["etag"]
    assert client.get("/stories.xml", headers={"if-none-match": etag}).status_code == 304


def test_per_user_etag_ignores_other_accounts_new_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    feed_sql(tmp_path, "ALTER TABLE posts ADD COLUMN updated_at TEXT")
    etag: str = client.get("/instagram.xml", params={"user": "someone"}).headers["etag"]
    feed_sql(
        tmp_path,
        "INSERT INTO posts (id, username, scraped_at) VALUES ('NEW', 'other', '2026-09-09T00:00:00+00:00')",
    )
    cached: Response = client.get(
        "/instagram.xml", params={"user": "someone"}, headers={"if-none-match": etag}
    )
    assert cached.status_code == 304
    assert client.get("/instagram.xml", headers={"if-none-match": etag}).status_code == 200


def test_missing_posts_table_returns_empty_instead_of_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # e.g. feed starts before the driver's first db_init() has created the table.
    client: TestClient = make_app(tmp_path, monkeypatch, seed="")  # an empty file, no table

    assert client.get("/instagram.xml").status_code == 200
    assert json_body(client.get("/users")) == []
    assert json_body(client.get("/health")) == {"ok": True, "posts": 0}


def test_etag_changes_when_a_row_is_merged_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A driver-side merge (e.g. a placeholder caption replaced once the real one renders) updates
    # an existing row without changing its scraped_at or the post count — updated_at is what the
    # ETag must key off, or FreshRSS keeps getting a 304 with the stale caption.
    client: TestClient = make_app(
        tmp_path,
        monkeypatch,
        seed=POSTS_UPDATED_AT
        + """
        INSERT INTO posts VALUES ('ABC', 'someone', 'carousel', '2 days ago',
            'Photo 1 of 2 by Someone, 5 likes', NULL, '2026-09-08T08:00:00+00:00', 'h1', NULL, NULL,
            '2026-09-08T09:00:00+00:00', '2026-09-08T08:00:00+00:00');
        """,
    )
    assert "Photo 1 of 2 by Someone" in client.get("/instagram.xml").text

    # Simulate the merge: real caption in, updated_at bumped, scraped_at/count untouched.
    second: Response = etag_changes(
        client,
        "/instagram.xml",
        partial(
            feed_sql,
            tmp_path,
            "UPDATE posts SET caption = 'The real caption', updated_at = '2026-09-08T12:00:00+00:00'"
            " WHERE id = 'ABC'",
        ),
    )
    assert "The real caption" in second.text


def test_feed_renders_extra_carousel_slides_and_avatar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(
        tmp_path,
        monkeypatch,
        seed=POSTS_TABLE
        + MEDIA_TABLE
        + ACCOUNTS_TABLE
        + """
        INSERT INTO posts VALUES ('C1', 'carouseler', 'carousel', '1 day ago', 'Look at these',
            'C1.jpg', '2026-09-08T08:00:00+00:00', 'h1', NULL, NULL, '2026-09-08T09:00:00+00:00');
        INSERT INTO media VALUES ('C1', 1, 'C1_1.jpg'), ('C1', 2, 'C1_2.jpg');
        INSERT INTO accounts VALUES ('carouseler', 'avatars/carouseler.jpg', '2026-09-08T08:00:00+00:00');
        """,
    )

    body: str = client.get("/instagram.xml").text
    assert "http://feed.test/media/C1.jpg" in body  # cover
    assert "http://feed.test/media/C1_1.jpg" in body
    assert "http://feed.test/media/C1_2.jpg" in body
    assert "http://feed.test/media/avatars/carouseler.jpg" in body


def test_etag_changes_when_a_carousel_slide_is_added(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(
        tmp_path,
        monkeypatch,
        seed=POSTS_UPDATED_AT
        + MEDIA_TABLE
        + """
        INSERT INTO posts VALUES ('C1', 'someone', 'carousel', '1 day ago', 'cap', 'C1.jpg',
            '2026-09-08T08:00:00+00:00', 'h1', NULL, NULL, '2026-09-08T09:00:00+00:00',
            '2026-09-08T08:00:00+00:00');
        """,
    )
    # a slide captured on a later run
    etag_changes(
        client,
        "/instagram.xml",
        partial(feed_sql, tmp_path, "INSERT INTO media VALUES ('C1', 1, 'C1_1.jpg')"),
    )


def test_etag_changes_when_an_avatar_is_captured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    feed_sql(tmp_path, ACCOUNTS_TABLE)
    second: Response = etag_changes(
        client,
        "/instagram.xml",
        partial(
            feed_sql,
            tmp_path,
            "INSERT INTO accounts VALUES ('someone', 'avatars/someone.jpg', '2026-09-08T12:00:00+00:00')",
        ),
    )
    assert "avatars/someone.jpg" in second.text


def test_per_user_etag_ignores_other_accounts_new_slides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(
        tmp_path,
        monkeypatch,
        seed=POSTS_UPDATED_AT
        + MEDIA_TABLE
        + """
        INSERT INTO posts VALUES ('C1', 'someone', 'carousel', '1 day ago', 'cap', 'C1.jpg',
            '2026-09-08T08:00:00+00:00', 'h1', NULL, NULL, NULL, '2026-09-08T08:00:00+00:00');
        INSERT INTO posts VALUES ('C2', 'other', 'carousel', '1 day ago', 'cap', 'C2.jpg',
            '2026-09-08T08:00:00+00:00', 'h2', NULL, NULL, NULL, '2026-09-08T08:00:00+00:00');
        """,
    )
    etag: str = client.get("/instagram.xml", params={"user": "someone"}).headers["etag"]
    feed_sql(tmp_path, "INSERT INTO media VALUES ('C2', 1, 'C2_1.jpg')")
    params: dict[str, str] = {"user": "someone"}
    headers: dict[str, str] = {"if-none-match": etag}
    assert client.get("/instagram.xml", params=params, headers=headers).status_code == 304
    feed_sql(tmp_path, "INSERT INTO media VALUES ('C1', 1, 'C1_1.jpg')")
    assert client.get("/instagram.xml", params=params, headers=headers).status_code == 200


def _add_story(tmp_path: Path, story_id: str, username: str, media_file: str, hours_ago: float = 1) -> None:
    scraped: str = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    feed_sql(
        tmp_path,
        (
            "INSERT INTO stories VALUES (?, ?, ?, 'story', ?, ?)",
            (story_id, username, media_file, f"{hours_ago:g}h", scraped),
        ),
    )


def test_stories_feed_lists_stored_stories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, STORIES_TABLE)
    _add_story(tmp_path, "s1", "alice", "stories/s1.jpg", hours_ago=1)
    _add_story(tmp_path, "s2", "bob", "stories/s2.jpg", hours_ago=30)

    body: str = client.get("/stories.xml").text
    assert "alice" in body
    assert "http://feed.test/media/stories/s1.jpg" in body
    assert "bob" in body  # stories no longer expire on their own schedule (see RETAIN_DAYS)


def test_stories_feed_empty_when_table_missing(app: TestClient) -> None:
    r: Response = app.get("/stories.xml")  # legacy schema: no stories table at all
    assert r.status_code == 200
    assert "<entry>" not in r.text


def test_stories_feed_etag_changes_when_a_story_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, STORIES_TABLE)
    _add_story(tmp_path, "s1", "alice", "stories/s1.jpg")
    assert "alice" in client.get("/stories.xml").text

    # Simulate the retention sweep removing the story (as _prune_expired_stories() eventually does).
    second: Response = etag_changes(
        client, "/stories.xml", partial(feed_sql, tmp_path, "DELETE FROM stories WHERE id = 's1'")
    )
    assert "alice" not in second.text


def test_opml_lists_every_account_plus_the_stories_feed(app: TestClient) -> None:
    r: Response = app.get("/opml")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/x-opml")

    assert ET.fromstring(r.text).tag == "opml"
    category: ET.Element = opml_category(r.text)
    assert category.get("text") == "Instagram"
    outlines: list[ET.Element] = category.findall("outline")
    # Not the aggregate feed: beside the per-account feeds it would show every post twice.
    assert opml_urls(r) == [
        "http://feed.test/stories.xml",
        "http://feed.test/instagram.xml?user=other",
        "http://feed.test/instagram.xml?user=someone",
    ]
    assert all(o.get("type") == "rss" for o in outlines)
    assert all(o.get("text") and o.get("htmlUrl") for o in outlines)
    assert r.headers["content-disposition"] == 'inline; filename="instadroid.opml"'
    # The category names the list itself as its Dynamic OPML URL, under the literal `frss` prefix
    # FreshRSS's importer matches, so a FreshRSS that imports the saved file keeps following it.
    assert 'xmlns:frss="https://freshrss.org/opml"' in r.text
    assert '<outline text="Instagram" title="Instagram" frss:opmlUrl="http://feed.test/opml">' in r.text
    assert "frss:ttl" not in r.text  # no OPML_FEED_TTL, no refresh interval


def test_opml_feed_ttl_is_written_as_freshrss_s_namespaced_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FreshRSS's importer reads the refresh interval from the literal qualified name `frss:ttl`, so
    the prefix in the document has to be `frss`, declared on the root."""
    monkeypatch.setenv("OPML_FEED_TTL", "300")
    client: TestClient = make_app(tmp_path, monkeypatch)
    r: Response = client.get("/opml")
    assert r.status_code == 200
    assert 'xmlns:frss="https://freshrss.org/opml"' in r.text
    assert r.text.count('frss:ttl="300"') == 3  # every feed outline, not the category

    monkeypatch.setenv("OPML_FEED_TTL", "0")
    assert "frss:ttl" not in make_app(tmp_path, monkeypatch, seed="").get("/opml").text  # already seeded


def test_opml_adds_the_aggregate_feed_when_asked(app: TestClient) -> None:
    default: Response = app.get("/opml")
    r: Response = app.get("/opml", params={"aggregate": "1"})
    assert r.status_code == 200 and r.headers["etag"] != default.headers["etag"]
    assert opml_urls(r) == ["http://feed.test/instagram.xml", *opml_urls(default)]
    assert 'frss:opmlUrl="http://feed.test/opml?aggregate=1"' in r.text  # the list it was asked as
    # The URL a reader subscribed with before the aggregate feed left the default.
    without: Response = app.get("/opml", params={"aggregate": "0"})
    assert opml_urls(without) == opml_urls(default)
    assert without.headers["etag"] == default.headers["etag"]


@pytest.mark.parametrize(
    ("host", "base"),
    [
        ("nas.lan:8000", "http://nas.lan:8000"),
        ("192.168.1.20:9000", "http://192.168.1.20:9000"),
        # A reader in a container can resolve localhost to ::1, which the server doesn't bind.
        ("localhost:8000", "http://127.0.0.1:8000"),
        ("localhost", "http://127.0.0.1"),
    ],
)
def test_opml_without_public_url_starts_feed_urls_with_the_address_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, base: str
) -> None:
    """A reader that reached /opml at an address can reach the feeds there too, with nothing configured."""
    client: TestClient = make_app(tmp_path, monkeypatch, public_url=None)
    r: Response = client.get("/opml", headers={"host": host})
    assert opml_urls(r) == [
        f"{base}/stories.xml",
        f"{base}/instagram.xml?user=other",
        f"{base}/instagram.xml?user=someone",
    ]
    assert f'frss:opmlUrl="{base}/opml"' in r.text
    # One address's outline is never served as another's 304.
    other: Response = client.get("/opml", headers={"host": "other.lan", "if-none-match": r.headers["etag"]})
    assert other.status_code == 200
    # Images are loaded by the person's browser, not the reader: they stay on PUBLIC_URL's default.
    assert "http://127.0.0.1:8000/media/ABC.jpg" in client.get("/instagram.xml", headers={"host": host}).text


def test_opml_with_public_url_ignores_the_address_asked(app: TestClient) -> None:
    r: Response = app.get("/opml", headers={"host": "nas.lan:8000"})
    assert all((url or "").startswith("http://feed.test/") for url in opml_urls(r))


def test_opml_escapes_and_quotes_unusual_usernames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    feed_sql(
        tmp_path,
        "INSERT INTO posts VALUES ('w1', 'a & b', 'photo', 'now', '', NULL,"
        " '2026-09-08T08:00:00+00:00', 'h3', NULL, NULL, NULL)",
    )

    r: Response = client.get("/opml")
    # opml_category() raises if the & wasn't escaped into valid XML
    weird: ET.Element = next(o for o in opml_category(r.text).findall("outline") if o.get("text") == "a & b")
    assert weird.get("xmlUrl") == "http://feed.test/instagram.xml?user=a%20%26%20b"


def test_opml_without_a_posts_table_is_a_503_not_an_outline_without_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader re-reading a Dynamic OPML that lists no accounts mutes every account feed, so before
    the scraper's first run the answer is an error it keeps its old list through."""
    client: TestClient = make_app(tmp_path, monkeypatch, seed="")  # an empty file, no table

    r: Response = client.get("/opml")
    assert r.status_code == 503
    assert "etag" not in r.headers
    # FreshRSS stops fetching the URL for 25 minutes by default after a 503 that names no delay.
    assert r.headers["retry-after"] == "60"
    assert json_body(r) == {
        "detail": "the scraper hasn't created the database yet; try again after its first run"
    }

    # A table with no posts yet is a real, if short, outline.
    feed_sql(tmp_path, "CREATE TABLE posts (id TEXT PRIMARY KEY, username TEXT)")
    r = client.get("/opml")
    assert r.status_code == 200
    assert opml_urls(r) == ["http://feed.test/stories.xml"]


def test_feed_images_carry_their_dimensions_and_a_thumbnail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    write_image(tmp_path / "media" / "ABC.jpg", (1080, 1350))
    body: str = client.get("/instagram.xml").text
    assert (
        'src="http://feed.test/media/ABC.jpg" alt="" width="1080" height="1350"'
        ' style="max-width:100%;height:auto"'
    ) in unescaped(body)
    assert '<media:thumbnail url="http://feed.test/media/ABC.jpg" height="1350" width="1080"/>' in body


@pytest.mark.parametrize(
    "stored",
    [None, b"not a jpeg at all"],  # in the DB but never written; truncated by a crash mid-write
    ids=["no-file", "not-an-image"],
)
def test_feed_image_without_a_readable_file_has_no_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: bytes | None
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    if stored is not None:
        (tmp_path / "media").mkdir(exist_ok=True)
        (tmp_path / "media" / "ABC.jpg").write_bytes(stored)
    body: str = unescaped(client.get("/instagram.xml").text)
    assert '<img src="http://feed.test/media/ABC.jpg" alt="" />' in body
    assert '<media:thumbnail url="http://feed.test/media/ABC.jpg"/>' in body


POSTED_AT_ONLY: str = (
    POSTS_TABLE
    + """
INSERT INTO posts VALUES ('h3', 'someone', 'photo', NULL, 'No relative date', NULL,
    '2026-09-08T08:00:00+00:00', 'h3', NULL, NULL, '2026-09-07T09:30:00+00:00');
"""
)


def test_feed_entry_dates_a_post_from_posted_at_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, seed=POSTED_AT_ONLY)
    body: str = unescaped(client.get("/instagram.xml").text)
    assert "<small>Posted 2026-09-07 09:30 UTC · saved 2026-09-08 08:00 UTC · " in body
    assert "<published>2026-09-07T09:30:00+00:00</published>" in body


def test_video_titles_get_a_play_marker(app: TestClient) -> None:
    body: str = app.get("/instagram.xml").text
    assert "<title>▶ other: video</title>" in body  # h2 is a video
    assert "<title>someone: Hi &lt;there&gt;</title>" in body  # photos unchanged


def test_stories_feed_images_carry_dimensions_and_a_thumbnail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, STORIES_TABLE)
    write_image(tmp_path / "media" / "stories" / "s1.webp", (1080, 1900))
    _add_story(tmp_path, "s1", "alice", "stories/s1.webp")
    body: str = client.get("/stories.xml").text
    assert 'width="1080" height="1900"' in unescaped(body)
    assert (
        '<media:thumbnail url="http://feed.test/media/stories/s1.webp" height="1900" width="1080"/>' in body
    )


def test_feed_entry_links_caption_mentions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    feed_sql(tmp_path, "UPDATE posts SET caption = 'shot by @photog #sunset' WHERE id = 'ABC'")
    body: str = client.get("/instagram.xml").text
    content: str = unescaped(body)
    assert '<a href="https://www.instagram.com/photog/">@photog</a>' in content
    assert "<title>someone: shot by @photog #sunset</title>" in body  # titles stay plain text
