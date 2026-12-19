"""The subscription routes: /instagram.xml and /stories.xml, the same as JSON Feed (/instagram.json,
/stories.json), /users and /opml."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from xml.etree.ElementTree import Element, SubElement, register_namespace, tostring

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from feedgen.entry import FeedEntry
from feedgen.feed import FeedGenerator
from shared.captions import profile_url
from shared.jsonvalues import JSON

from . import groups, queries, render, settings
from .entries import Entry, alert_entries, post_entries, story_entries

router: APIRouter = APIRouter()


KINDS: dict[str, str] = {
    "photo": "photo",
    "carousel": "carousel",
    "reel": "video",
    "video": "video",
    "post": "post",
}
JSON_FEED: str = "application/feed+json"
INSTAGRAM_HOME: str = "https://www.instagram.com/"
# FreshRSS's OPML extension namespace, which its importer reads per-feed settings (frss:ttl, the
# refresh interval) and a category's Dynamic OPML URL (frss:opmlUrl) from. The prefix has to be
# literally "frss": the importer matches the qualified name.
FRSS_NS: str = "https://freshrss.org/opml"
register_namespace("frss", FRSS_NS)


def _kinds(kind: str | None) -> tuple[str, ...]:
    """?kind=photo,reel as the stored kinds it selects; 422 for a name not in KINDS."""
    names: list[str] = [k.strip().lower() for k in (kind or "").split(",") if k.strip()]
    unknown: list[str] = [k for k in names if k not in KINDS]
    if unknown:
        raise HTTPException(422, f"unknown kind {', '.join(unknown)} (one of: {', '.join(KINDS)})")
    return tuple(sorted({KINDS[k] for k in names}))


def _since(since: str | None) -> str | None:
    """?since= as a UTC ISO timestamp. A date is its midnight, and a time without an offset is read, in
    the TZ setting's zone; 422 when it's neither a date nor a time."""
    if not since:
        return None
    parsed: datetime
    try:
        parsed = datetime.fromisoformat(since.strip())
    except ValueError:
        raise HTTPException(422, f"since={since!r} is not an ISO date or time") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=settings.ZONE)
    return parsed.astimezone(UTC).isoformat()


def _atom(feed_url: str, title: str, entries: list[Entry], etag: str) -> Response:
    fg: FeedGenerator = render.new_feed(feed_url, title)
    fe: FeedEntry
    e: Entry
    for e in entries:
        fe = fg.add_entry(order="append")
        fe.id(e.id)
        fe.title(e.title)
        fe.link(href=e.url)
        if e.author:
            fe.author(name=e.author)
        fe.updated(e.updated)
        if e.published:
            fe.published(e.published)
        if e.image:
            render.thumbnail(fe, e.image, e.image_size)
        fe.content(e.html, type="html")
    return Response(fg.atom_str(pretty=True), media_type="application/atom+xml", headers={"ETag": etag})


def _json_item(e: Entry) -> dict[str, JSON]:
    item: dict[str, JSON] = {
        "id": e.id,
        "url": e.url,
        "title": e.title,
        "content_html": e.html,
        "date_modified": e.updated.isoformat(),
    }
    if e.published:
        item["date_published"] = e.published.isoformat()
    if e.image:
        item["image"] = render.media_url(e.image)
    if e.author:
        author: dict[str, JSON] = {"name": e.author, "url": profile_url(e.author)}
        if e.avatar:
            author["avatar"] = render.media_url(e.avatar)
        item["authors"] = [author]
    return item


def _json(feed_url: str, title: str, home: str, entries: list[Entry], etag: str) -> Response:
    """A JSON Feed 1.1 document (https://www.jsonfeed.org/version/1.1/)."""
    body: dict[str, JSON] = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": title,
        "home_page_url": home,
        "feed_url": feed_url,
        "items": [_json_item(e) for e in entries],
    }
    return Response(json.dumps(body, ensure_ascii=False), media_type=JSON_FEED, headers={"ETag": etag})


def _respond(fmt: str, feed_url: str, title: str, home: str, entries: list[Entry], etag: str) -> Response:
    """`entries` as JSON Feed for "json", else as Atom."""
    if fmt == "json":
        return _json(feed_url, title, home, entries, etag)
    return _atom(feed_url, title, entries, etag)


_KIND_HELP: str = "Comma-separated: photo, carousel, reel (or video), post."
_SINCE_HELP: str = "Posts from this ISO date or time on; without an offset, in the TZ setting's zone."
_Q_HELP: str = "Posts whose caption contains this text (case-insensitive for ASCII)."
_GROUP_HELP: str = "The accounts of one group in GROUPS_FILE; 404 for a group it doesn't name."


@dataclass(frozen=True)
class PostParams:
    """The posts feeds' query parameters, which FastAPI reads into this for each request."""

    user: str | None = None
    group: Annotated[str | None, Query(description=_GROUP_HELP)] = None
    kind: Annotated[str | None, Query(description=_KIND_HELP)] = None
    since: Annotated[str | None, Query(description=_SINCE_HELP)] = None
    q: Annotated[str | None, Query(description=_Q_HELP)] = None
    limit: int = 200


def _posts_feed(request: Request, fmt: str, p: PostParams) -> Response:
    members: tuple[str, ...] | None = groups.members(groups.load(), p.group) if p.group else None
    users: tuple[str, ...] | None = members
    if p.user:  # one account, within the group when both are given
        users = (p.user,) if members is None or p.user in members else ()
    where: queries.PostFilter = queries.PostFilter(users, _kinds(p.kind), _since(p.since), p.q or None)
    con: sqlite3.Connection
    etag: str
    not_modified: Response | None
    with queries.connection() as con:
        # Open failure alerts go first in the aggregate feed, where a reader is already looking.
        alerts: list[sqlite3.Row] = [] if users is not None else queries.open_alerts(con)
        etag, not_modified = render.cached(
            request,
            fmt,
            p.user,
            p.group,
            members,
            where.kinds,
            where.since,
            where.q,
            p.limit,
            *queries.feed_signal(con, users, alerts),
        )
        if not_modified:
            return not_modified
        entries: list[Entry] = alert_entries(alerts) + post_entries(con, queries.posts(con, where, p.limit))
    feed_url: str = render.feed_url(
        settings.PUBLIC_URL,
        f"/instagram.{fmt}",
        token=False,
        user=p.user,
        group=p.group,
        kind=p.kind,
        since=p.since,
        q=p.q,
    )
    title: str = f"Instagram — {p.user or p.group}" if p.user or p.group else "Instagram — Following"
    home: str = profile_url(p.user) if p.user else INSTAGRAM_HOME
    return _respond(fmt, feed_url, title, home, entries, etag)


def _stories_feed(request: Request, fmt: str, limit: int) -> Response:
    con: sqlite3.Connection
    etag: str
    not_modified: Response | None
    with queries.connection() as con:
        etag, not_modified = render.cached(request, fmt, limit, *queries.stories_stats(con))
        if not_modified:
            return not_modified
        entries: list[Entry] = story_entries(queries.stories(con, limit))
    feed_url: str = f"{settings.PUBLIC_URL}/stories.{fmt}"
    return _respond(fmt, feed_url, "Instagram — Stories", INSTAGRAM_HOME, entries, etag)


# responses= for each feed route, written out on each: FastAPI types that parameter as
# dict[int | str, dict[str, Any]], which only a literal in place matches without an Any of our own.
@router.get(
    "/instagram.xml",
    response_class=Response,
    responses={200: {"content": {"application/atom+xml": {}}, "description": "An Atom feed."}, 304: {}},
    summary="Posts feed",
)
def feed(request: Request, p: Annotated[PostParams, Depends()]) -> Response:
    """Stored posts as Atom, newest first. `user` narrows it to one account and `group` to one group's,
    and `kind`, `since` and `q` narrow it further; `limit` is capped at 500."""
    return _posts_feed(request, "xml", p)


@router.get(
    "/instagram.json",
    response_class=Response,
    responses={
        200: {"content": {"application/feed+json": {}}, "description": "A JSON Feed 1.1 document."},
        304: {},
    },
    summary="Posts feed, as JSON Feed",
)
def json_feed(request: Request, p: Annotated[PostParams, Depends()]) -> Response:
    """/instagram.xml's entries, with the same parameters, as JSON Feed 1.1."""
    return _posts_feed(request, "json", p)


@router.get(
    "/stories.xml",
    response_class=Response,
    responses={200: {"content": {"application/atom+xml": {}}, "description": "An Atom feed."}, 304: {}},
    summary="Stories feed",
)
def stories_feed(request: Request, limit: int = 200) -> Response:
    """Stored story frames as Atom, newest first; `limit` is capped at 500."""
    return _stories_feed(request, "xml", limit)


@router.get(
    "/stories.json",
    response_class=Response,
    responses={
        200: {"content": {"application/feed+json": {}}, "description": "A JSON Feed 1.1 document."},
        304: {},
    },
    summary="Stories feed, as JSON Feed",
)
def stories_json_feed(request: Request, limit: int = 200) -> Response:
    """/stories.xml's entries as JSON Feed 1.1."""
    return _stories_feed(request, "json", limit)


@router.get("/users", summary="Accounts with stored posts")
def users() -> list[str]:
    """Every username with at least one stored post, sorted."""
    con: sqlite3.Connection
    with queries.connection() as con:
        return queries.usernames(con)


def feed_outline(text: str, xml_url: str, html_url: str) -> Element:
    """One feed of a subscription list, with the FreshRSS refresh interval when OPML_FEED_TTL sets one."""
    outline: Element = Element("outline", type="rss", text=text, title=text, xmlUrl=xml_url, htmlUrl=html_url)
    if settings.OPML_FEED_TTL > 0:
        outline.set(f"{{{FRSS_NS}}}ttl", str(settings.OPML_FEED_TTL))
    return outline


def category_outline(
    base: str,
    title: str = "Instagram",
    *,
    group: str | None = None,
    ungrouped: bool = False,
    aggregate: bool = False,
) -> Element:
    """A category a subscription list nests its feeds under. Its `frss:opmlUrl` is the list of that
    category alone (/opml with `group`, `ungrouped` and `aggregate`): FreshRSS makes a category imported from a file
    with it a Dynamic OPML one, which it then keeps in step with that URL, and ignores it in an outline
    it fetched itself, whose feeds it all puts in the one category that follows it."""
    category: Element = Element("outline", text=title, title=title)
    own_url: str = render.feed_url(
        base, "/opml", group=group, ungrouped="1" if ungrouped else None, aggregate="1" if aggregate else None
    )
    category.set(f"{{{FRSS_NS}}}opmlUrl", own_url)
    return category


def instagram_category(base: str, aggregate: bool, accounts: list[str], ungrouped: bool) -> Element:
    """The "Instagram" category: the aggregate feed when asked, the stories feed, and `accounts`."""
    category: Element = category_outline(base, ungrouped=ungrouped, aggregate=aggregate)
    if aggregate:
        category.append(
            feed_outline("Instagram — Following", render.feed_url(base, "/instagram.xml"), INSTAGRAM_HOME)
        )
    category.append(
        feed_outline("Instagram — Stories", render.feed_url(base, "/stories.xml"), INSTAGRAM_HOME)
    )
    _add_accounts(category, base, accounts)
    return category


def _add_accounts(category: Element, base: str, accounts: list[str]) -> None:
    u: str
    for u in accounts:
        category.append(feed_outline(u, render.feed_url(base, "/instagram.xml", user=u), profile_url(u)))


def _group_category(base: str, name: str, accounts: list[str]) -> Element:
    category: Element = category_outline(base, name, group=name)
    _add_accounts(category, base, accounts)
    return category


def _categories(
    base: str,
    configured: groups.Groups,
    usernames: list[str],
    aggregate: bool,
    group: str | None,
    ungrouped: bool,
) -> list[Element]:
    """The categories of one /opml answer. Without groups, one "Instagram" category of everything. With
    them, a category per group that lists an account (each account under its first group), then
    "Instagram" with the rest; `group` (one the file names) or `ungrouped` asks for just one of those,
    the list each category names as its Dynamic OPML URL."""
    first: dict[str, str] = configured.first_group()
    if group is not None:
        return [_group_category(base, group, [u for u in usernames if first.get(u) == group])]
    rest: list[str] = [u for u in usernames if u not in first]
    if ungrouped or not configured.members:
        return [instagram_category(base, aggregate, rest, ungrouped=ungrouped)]
    out: list[Element] = []
    name: str
    for name in configured.members:
        accounts: list[str] = [u for u in usernames if first.get(u) == name]
        if accounts:
            out.append(_group_category(base, name, accounts))
    return [*out, instagram_category(base, aggregate, rest, ungrouped=True)]


def opml_document(categories: list[Element], *, created: bool = True) -> bytes:
    """An OPML file of `categories`, its head dated now when `created`."""
    root: Element = Element("opml", version="2.0")
    head: Element = SubElement(root, "head")
    SubElement(head, "title").text = "Instadroid"
    if created:
        SubElement(head, "dateCreated").text = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    SubElement(root, "body").extend(categories)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(root, encoding="unicode").encode()


@router.get(
    "/opml",
    response_class=Response,
    responses={
        200: {"content": {"text/x-opml": {}}, "description": "An OPML outline."},
        304: {},
        404: {"description": "`group` names a group GROUPS_FILE doesn't."},
        503: {
            "description": "The scraper hasn't created the database yet, so the outline would be empty, or"
            " GROUPS_FILE can't be read. Carries `Retry-After`."
        },
    },
    summary="Subscription list",
)
def opml(
    request: Request,
    aggregate: bool = False,
    group: Annotated[str | None, Query(description="Only this group's category.")] = None,
    ungrouped: Annotated[bool, Query(description="Only the category of accounts in no group.")] = False,
) -> Response:
    """One OPML outline nesting the stories feed and one per-account feed per username in /users — a
    single FreshRSS import subscribes to every account instead of pasting ?user= URLs in one at a time.
    `aggregate=1` adds the aggregate feed too; a reader dedupes entries within a feed, so beside the
    per-account feeds it shows every post twice. The feed URLs start with PUBLIC_URL when that is set,
    else with the address this request came in on. Each category names its own list as its FreshRSS
    Dynamic OPML URL, so a FreshRSS that imports the saved file keeps following it.
    With GROUPS_FILE, each group is a category of its own, and the "Instagram" category holds the
    stories feed and the accounts in no group; `group=` or `ungrouped=1` answers one category alone.
    Before the scraper's first start there is no posts table, and the answer is a 503 rather than an
    outline without accounts: a reader re-reading it as a Dynamic OPML would mute every account feed."""
    configured: groups.Groups = groups.load()
    con: sqlite3.Connection
    usernames: list[str]
    with queries.connection() as con:
        if not queries.has_posts_table(con):
            raise HTTPException(
                503,
                "the scraper hasn't created the database yet; try again after its first run",
                headers={"Retry-After": settings.RETRY_AFTER},
            )
        usernames = queries.usernames(con)
    if group is not None:
        groups.members(configured, group)  # 404 for a group the file doesn't name
    base: str = render.feed_base(request)
    etag: str
    not_modified: Response | None
    etag, not_modified = render.cached(
        request,
        base,
        settings.FEED_TOKEN,
        settings.OPML_FEED_TTL,
        aggregate,
        group,
        ungrouped,
        repr(configured.members),
        *usernames,
    )
    if not_modified:
        return not_modified
    xml_bytes: bytes = opml_document(_categories(base, configured, usernames, aggregate, group, ungrouped))
    # The filename is for "save, then import the file": FreshRSS guesses a file's type from its name,
    # so a browser's default name for this path ("opml", no extension) still imports, but a renamed
    # download does too as long as it keeps the extension.
    headers: dict[str, str] = {"ETag": etag, "Content-Disposition": 'inline; filename="instadroid.opml"'}
    return Response(xml_bytes, media_type="text/x-opml; charset=utf-8", headers=headers)
