"""FEED_TOKEN: auth on every path but /health, signed media URLs, token-carrying OPML, log redaction."""

import base64
import logging
import re
from pathlib import Path
from typing import TypedDict

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.feedclient import FRSS, TOKEN, bearer, make_app, opml_category, opml_urls, shared_app, write_image


class Credentials(TypedDict, total=False):
    """The ways a request can carry the token, as TestClient.get() keyword arguments."""

    headers: dict[str, str]
    params: dict[str, str]


@pytest.fixture(scope="module")
def token_app(tmp_path_factory: pytest.TempPathFactory) -> TestClient:
    """A feed server with FEED_TOKEN set, for the tests that only read it."""
    return shared_app(tmp_path_factory.mktemp("token"), token=TOKEN)


def _basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


def test_serving_beyond_localhost_without_a_token_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("FEED_HOST", "0.0.0.0")
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        make_app(tmp_path, monkeypatch)
    assert "FEED_HOST=0.0.0.0 without FEED_TOKEN: every feed and media file is readable" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        make_app(tmp_path, monkeypatch, seed="", token=TOKEN)  # the database is already seeded
    assert "without FEED_TOKEN" not in caplog.text


@pytest.mark.parametrize(
    ("public_url", "feed_host", "expected"),
    [
        ("feed.test:8000", "127.0.0.1", "PUBLIC_URL=feed.test:8000 has no http:// or https:// scheme"),
        ("http://localhost:8000", "127.0.0.1", "PUBLIC_URL=http://localhost:8000 names localhost"),
        ("http://localhost:8000", "0.0.0.0", ""),  # bound on every address, ::1 included
        ("http://127.0.0.1:8000", "127.0.0.1", ""),
        ("https://feeds.example", "127.0.0.1", ""),
    ],
)
def test_a_public_url_a_reader_cannot_use_is_warned_about(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    public_url: str,
    feed_host: str,
    expected: str,
) -> None:
    monkeypatch.setenv("FEED_HOST", feed_host)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        # The token keeps the FEED_HOST warning out of the way.
        client: TestClient = make_app(tmp_path, monkeypatch, public_url=public_url, token=TOKEN)
    if expected:
        assert expected in caplog.text
    else:
        assert "PUBLIC_URL=" not in caplog.text
    assert client.get("/health").status_code == 200


def test_without_a_token_everything_stays_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch)
    path: str
    for path in ("/instagram.xml", "/stories.xml", "/opml", "/users", "/status", "/subscribe", "/health"):
        assert client.get(path).status_code == 200, path
    assert "sig=" not in client.get("/instagram.xml").text


@pytest.mark.parametrize(
    "path",
    ["/instagram.xml", "/stories.xml", "/opml", "/users", "/status", "/subscribe", "/openapi.json"],
)
def test_every_path_needs_the_token(token_app: TestClient, path: str) -> None:
    r: Response = token_app.get(path)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Basic realm="instadroid"'  # so a browser prompts


def test_health_stays_open_for_the_compose_healthcheck(token_app: TestClient) -> None:
    assert token_app.get("/health").status_code == 200


@pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": bearer()},
        {"headers": _basic("freshrss", TOKEN)},
        {"headers": _basic("", TOKEN)},
        {"params": {"token": TOKEN}},
    ],
)
def test_the_token_is_accepted_as_bearer_basic_or_query(token_app: TestClient, kwargs: Credentials) -> None:
    assert token_app.get("/instagram.xml", **kwargs).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        bearer("wrong"),
        bearer(f"{TOKEN}x"),
        _basic(TOKEN, "wrong"),  # the token as the username doesn't count
        {"Authorization": "Basic !!!not-base64"},
        {"Authorization": "Bearer "},
    ],
)
def test_wrong_or_malformed_credentials_are_rejected(token_app: TestClient, headers: dict[str, str]) -> None:
    assert token_app.get("/instagram.xml", headers=headers).status_code == 401


def test_feed_media_urls_are_signed_for_their_own_file_and_load_without_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = make_app(tmp_path, monkeypatch, token=TOKEN)
    write_image(tmp_path / "media" / "ABC.jpg", (10, 10))
    write_image(tmp_path / "media" / "other.jpg", (10, 10))
    body: str = client.get("/instagram.xml", params={"token": TOKEN}).text
    assert TOKEN not in body  # the feed content never carries the token itself
    signed: re.Match[str] | None = re.search(r"http://feed\.test(/media/ABC\.jpg)\?sig=(\w+)", body)
    assert signed is not None
    assert client.get(f"{signed[1]}?sig={signed[2]}").status_code == 200
    assert client.get(signed[1]).status_code == 401
    assert client.get(f"{signed[1]}?sig=" + "0" * 32).status_code == 401
    assert client.get(f"/media/other.jpg?sig={signed[2]}").status_code == 401  # only its own file


def test_opml_feed_urls_carry_the_token(token_app: TestClient) -> None:
    r: Response = token_app.get("/opml", headers=bearer())
    assert opml_category(r.text).get(f"{{{FRSS}}}opmlUrl") == f"http://feed.test/opml?token={TOKEN}"
    assert set(opml_urls(r)) == {
        f"http://feed.test/stories.xml?token={TOKEN}",
        f"http://feed.test/instagram.xml?user=someone&token={TOKEN}",
        f"http://feed.test/instagram.xml?user=other&token={TOKEN}",
    }


def test_feed_token_can_come_from_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret: Path = tmp_path / "feed_token"
    secret.write_text(TOKEN + "\n")
    monkeypatch.setenv("FEED_TOKEN_FILE", str(secret))
    client: TestClient = make_app(tmp_path, monkeypatch)
    assert client.get("/instagram.xml").status_code == 401
    assert client.get("/instagram.xml", params={"token": TOKEN}).status_code == 200


def test_access_log_blanks_the_token_and_still_skips_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_app(tmp_path, monkeypatch)
    from feedserver import auth

    def record(path: str) -> logging.LogRecord:
        args: tuple[str | int, ...] = ("127.0.0.1:5000", "GET", path, "1.1", 200)
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)

    log_filter: auth.SkipHealthcheck = auth.SkipHealthcheck()
    feed: logging.LogRecord = record(f"/instagram.xml?user=a&token={TOKEN}&limit=5")
    assert log_filter.filter(feed)
    assert TOKEN not in feed.getMessage()
    assert "/instagram.xml?user=a&token=REDACTED&limit=5" in feed.getMessage()
    assert not log_filter.filter(record("/health"))
    assert log_filter.filter(record("/instagram.xml"))
    assert log_filter.filter(record("/instagram.xml?user=healthy_eats"))  # not a /health request
