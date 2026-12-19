"""Turn a real hierarchy dump into a replay fixture for a version profile.

    promote-dump local/data/debug/last_hierarchy.xml v424 home_feed_446
    promote-dump --update v424        # re-record every v424 fixture's expectations

Writes app/igprofiles/<profile>/fixtures/<name>.xml, with the accounts, display names, places and
captions it can identify replaced by placeholders, and <name>.expected.json, what the parsers find
in it (tests/test_replay.py checks that stays true). Then it prints every text value still left in
the dump: pseudonymizing only catches what the parsers recognise, so read that list before
committing and fix anything personal by hand (then run --update).

Parsing an unfamiliar version's dump under the previous profile is also the quickest drift check:
a feed screen that yields no posts, or posts without captions, means selectors need updating.
Needs the app's requirements (run it from the dev venv); never touches a device.
"""

import argparse
import json
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import igprofiles
from igprofiles import BaseProfile, screens
from igprofiles.base import Selectors
from igprofiles.screens import id_matches
from instadroid import parsing, versioning
from lxml import etree
from shared import jsonvalues
from shared.jsonvalues import JSON

from devtools import ROOT

# UI chrome that is the same for everyone; left out of the review list.
_CHROME: re.Pattern[str] = re.compile(
    r"^(Back|Home|Overview|Send post\..*|Like|Comment|Save|More|Following|For you|\d+(:\d+)?( [AP]M)?|"
    r"\d+ (second|minute|hour|day|week)s? ago|[A-Z][a-z]+ \d{1,2}(, \d{4})?|Yesterday|Battery.*|Ethernet\.)$"
)


# The placeholders identifiers() writes: each prefix, before a number, and what it stands for.
PLACEHOLDER_KINDS: dict[str, str] = {
    "user": "username",
    "Place ": "place",
    "Display ": "display name",
    "Caption ": "caption",
    "Note ": "note",
    "Artist ": "audio credit",
    "Track ": "audio credit",
}


def expected(xml: str) -> JSON:
    return jsonvalues.loads(json.dumps(parsing.parse_screen(xml)))  # plain JSON types, as stored


def write_expected(xml_path: Path, found: parsing.ScreenParse) -> Path:
    """Record what the parsers found in a fixture as its .expected.json. The same text as dumping
    expected(xml): the JSON round trip changes no value json.dumps writes."""
    out: Path = xml_path.with_suffix(".expected.json")
    out.write_text(json.dumps(found, indent=1, ensure_ascii=False) + "\n")
    return out


def fixture_problems(profile: BaseProfile, recorded: Path) -> list[str]:
    """What's wrong with a fixture under `profile`, given its .expected.json (tests/test_replay.py and
    `new-profile validate`): it no longer parses as recorded, or, named after a screen (feed_445.xml,
    home_feed_444.xml, ...), it lacks a selector key the scraper needs there beyond what the parsers
    read (see igprofiles/screens.py)."""
    problems: list[str] = []
    name: str = recorded.name.removesuffix(".expected.json")
    xml: str = recorded.with_name(f"{name}.xml").read_text()
    with versioning.using(profile):
        parsed: JSON = expected(xml)
    if parsed != jsonvalues.loads(recorded.read_text()):
        problems.append(
            f"{recorded.name} no longer parses as recorded (re-record with promote-dump --update)"
        )
    screen: str = screens.screen_of_fixture(name)
    missing: list[str]
    if screen in screens.SCREENS and (
        missing := screens.check_screen(xml, screen, profile.selectors).missing_required
    ):
        problems.append(f"fixture {name}.xml is missing required keys {', '.join(missing)}")
    return problems


# What identifiers() reads names out of, compiled once: it runs on every attribute of every node.
_BY_DISPLAY: re.Pattern[str] = re.compile(r"\bby ([^,]+),")
_MENTION: re.Pattern[str] = re.compile(r"(?:\b(?:Liked by|by|of)\s|@)([\w.]{3,30})\b")
_LEADING_HANDLE: re.Pattern[str] = re.compile(r"^([\w.]{3,30})(?: and \d+ others?$|'s story\b)")
_NOTE: re.Pattern[str] = re.compile(r"^([\w.]{3,30}) shared a note: (.*)$", re.S)
_COLLAB: re.Pattern[str] = re.compile(r"^([\w.]{3,30}) and ([\w.]{3,30})$")
_AUDIO: re.Pattern[str] = re.compile(r"^\s*(.+?) · (.+?)\s*$")
_MEDIA_BY: re.Pattern[str] = re.compile(r"^(?:Photo|Video|Reel|Carousel)(?: \d+ of \d+)? by ([^,]+),")
_FOLLOW: re.Pattern[str] = re.compile(r"^Follow (.+)$")
_MESSAGE: re.Pattern[str] = re.compile(r"^Message (.+)$", re.S)
_COUNT: re.Pattern[str] = re.compile(r"^[\d,.]+[KM]? (followers?|following|subscriptions?)$", re.I)
_OWN_HANDLE: re.Pattern[str] = re.compile(r"[a-z0-9_.]{3,30}")


def word_pattern(values: Iterable[str], folded: frozenset[str] = frozenset()) -> re.Pattern[str] | None:
    """One regex finding any of `values` as a whole word, so "ab" isn't found inside "ab_c" or "ab.c",
    longest first; a value in `folded` matches ignoring case. None for no values. pseudonymize() replaces
    what this finds, and leak-scan searches with it, so the two find the same things."""
    ordered: list[str] = sorted(values, key=len, reverse=True)  # "ab_c" before "ab"
    if not ordered:
        return None
    alternatives: str = "|".join(rf"(?i:{re.escape(v)})" if v in folded else re.escape(v) for v in ordered)
    return re.compile(rf"(?<![\w.])(?:{alternatives})(?!\w)")


def identifiers(xml: str) -> dict[str, str]:
    """{value: placeholder} for every account, display name, place, caption and other personal text the
    parsers find in a dump, or that sits where one would (the active profile's selectors). leak-scan
    reads real dumps through this too, to know what to search the repository for."""
    return _identifiers(etree.fromstring(xml.encode()), parsing.parse_screen(xml))


def _identifiers(root: etree._Element, found: parsing.ScreenParse) -> dict[str, str]:
    """identifiers() of the dump `root` is, which the parsers found `found` in."""
    names: dict[str, str] = {}

    def alias(value: str, kind: str) -> None:
        if value and value not in names:
            names[value] = f"{kind}{sum(v.startswith(kind) for v in names.values()) + 1}"

    m: re.Match[str] | None
    p: parsing.ParsedPost
    for p in found["posts"]:
        alias(p["username"], "user")
        alias(p["place"], "Place ")
        if m := _BY_DISPLAY.search(p["alt"]):
            alias(m.group(1), "Display ")
        alias(p["caption"].rstrip("…").strip(), "Caption ")
    item: parsing.StoryItem
    for item in found["story_tray"]:
        alias(item["username"], "user")
    username: str
    for username in found["following_list"]:
        alias(username, "user")
    selectors: Selectors = versioning.PROFILE.selectors
    value: str | None
    n: etree._Element
    attr: str
    handle: str
    for n in root.iter("node"):  # names on screen that no parser returns
        for attr in ("text", "content-desc"):
            value = n.get(attr) or ""
            # A card header the post parser skipped (a suggested post, a card cut off at the edge).
            if m := selectors["header_desc"].match(value):
                alias(m["user"], "user")
                alias(m["place"] or "", "Place ")
            # Every story tray item, including the logged-in account's own (index 0, never parsed).
            if m := selectors["story_item_desc"].match(value):
                alias(m["user"], "user")
            # "Liked by <someone>", "by <someone>", an @mention, "<someone> and 3 others",
            # "Profile picture of <someone>", "<someone>'s story", "<someone> shared a note: <text>".
            handles: list[str] = [h[1] for h in _MENTION.finditer(value)]
            handles += [h[1] for h in _LEADING_HANDLE.finditer(value)]
            if m := _NOTE.match(value):
                handles.append(m.group(1))
                alias(m.group(2).strip(), "Note ")
            # A collab post's two authors; both lowercase-initial, so "Search and explore" stays.
            if (m := _COLLAB.match(value)) and not (m.group(1)[0].isupper() or m.group(2)[0].isupper()):
                handles += [m.group(1), m.group(2)]
            for handle in handles:
                if handle not in ("others", "you") and not handle[0].isupper():
                    alias(handle, "user")
            # A Reel's audio credit, "<artist> · <track>" (or "<account> · Original audio").
            if m := _AUDIO.match(value):
                alias(m.group(1), "Artist ")
                if m.group(2) != "Original audio":
                    alias(m.group(2), "Track ")
            # A media description on a card no parser returned: "Reel by <display name>, 82 likes, ...".
            if m := _MEDIA_BY.match(value):
                alias(m.group(1), "Display ")
            # "Follow <display name>" on a suggested account.
            if (m := _FOLLOW.match(value)) and m.group(1) not in ("back", "Back"):
                alias(m.group(1), "Display ")
            # A Following-list row's "Message <display name>" button; its subtitle repeats the name.
            if m := _MESSAGE.match(value):
                alias(m.group(1), "Display ")
            # The account's own counts on its profile and Following list.
            if m := _COUNT.match(value):
                names.setdefault(value, f"0 {m.group(1)}")
        # The logged-in account's username, as the title of its own Following list.
        if id_matches(n.get("resource-id") or "", "action_bar_title") and _OWN_HANDLE.fullmatch(
            n.get("text") or ""
        ):
            alias(n.get("text") or "", "user")
    return names


def pseudonymize(xml: str) -> str:
    """Replace every account, display name, place and caption the parsers find with a placeholder."""
    root: etree._Element = etree.fromstring(xml.encode())
    _scrub(root, _identifiers(root, parsing.parse_screen(xml)))
    return etree.tostring(root, encoding="unicode", xml_declaration=False)


def _scrub(root: etree._Element, names: dict[str, str]) -> None:
    """Replace each of `names` in the dump `root` is with its placeholder, in place."""
    pattern: re.Pattern[str] | None = word_pattern(names)
    if pattern is None:
        return
    n: etree._Element
    attr: str
    value: str | None
    for n in root.iter("node"):
        for attr in ("text", "content-desc", "hint"):
            if value := n.get(attr):
                n.set(attr, pattern.sub(lambda m: names[m.group(0)], value))


def leftover_text(root: etree._Element) -> list[str]:
    """Every text value left in a dump, less the UI chrome that is the same for everyone."""
    values: set[str] = {n.get(a) or "" for n in root.iter("node") for a in ("text", "content-desc", "hint")}
    return sorted(v for v in values if v and not _CHROME.match(v))


def summary(found: parsing.ScreenParse) -> str:
    """What the parsers found in a screen, in a line."""
    posts: list[parsing.ParsedPost] = found["posts"]
    return (
        f"{len(posts)} post(s) ({sum(bool(p['caption']) for p in posts)} captioned,"
        f" {sum(bool(p['complete']) for p in posts)} complete), {len(found['story_tray'])} story tray item(s),"
        f" {len(found['following_list'])} following row(s)"
    )


type Shape = tuple[list[tuple[str, bool, bool, bool, bool]], list[bool], int]


def shape(found: parsing.ScreenParse) -> Shape:
    """What must survive pseudonymizing: card count and structure, not the text."""
    return (
        [
            (p["kind"], p["complete"], p["headless"], bool(p["caption"]), bool(p["bounds"]))
            for p in found["posts"]
        ],
        [i["seen"] for i in found["story_tray"]],
        len(found["following_list"]),
    )


@dataclass
class Promoted:
    xml_path: Path
    result: parsing.ScreenParse
    leftovers: list[str]


def promote(dump: Path, profile_name: str, name: str) -> Promoted:
    """Scrub `dump` into igprofiles/<profile>/fixtures/<name>.xml and record what the parsers find in
    it under that profile. Raises ValueError, writing nothing, if scrubbing changed what parses."""
    raw: str = dump.read_text()
    root: etree._Element = etree.fromstring(raw.encode())  # scrubbed in place: the fixture's tree
    with versioning.using(igprofiles.load(profile_name)):
        before: parsing.ScreenParse = parsing.parse_screen(raw)
        _scrub(root, _identifiers(root, before))
        clean: str = etree.tostring(root, encoding="unicode", xml_declaration=False)
        result: parsing.ScreenParse = parsing.parse_screen(clean)
        if shape(result) != shape(before):
            raise ValueError(
                f"pseudonymizing {dump.name} changed what the parsers find; not writing a fixture"
            )
    xml_path: Path = igprofiles.fixture(profile_name, f"{name}.xml")
    xml_path.parent.mkdir(exist_ok=True)
    xml_path.write_text("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n" + clean + "\n")
    write_expected(xml_path, result)
    return Promoted(xml_path, result, leftover_text(root))


def rerecord(profile_name: str) -> list[Path]:
    """Re-record every fixture's .expected.json under `profile_name`'s current selectors."""
    with versioning.using(igprofiles.load(profile_name)):
        return [
            write_expected(xml_path, parsing.parse_screen(xml_path.read_text()))
            for xml_path in sorted(igprofiles.fixtures_dir(profile_name).glob("*.xml"))
        ]


def print_promoted(promoted: Promoted) -> None:
    print(f"wrote {promoted.xml_path.relative_to(ROOT)} (+ .expected.json):")
    print(f"  {summary(promoted.result)}")
    print("\nReview before committing — text still in the fixture:")
    value: str
    for value in promoted.leftovers:
        print("  ", value)


class Options(argparse.Namespace):
    update: bool
    args: list[str]


def main(argv: Sequence[str] | None = None) -> None:
    ap: argparse.ArgumentParser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--update", action="store_true", help="re-record expectations for existing fixtures")
    ap.add_argument("args", nargs="+", help="DUMP PROFILE NAME, or with --update just PROFILE")
    opts: Options = ap.parse_args(argv, namespace=Options())
    profile_name: str
    if opts.update:
        (profile_name,) = opts.args
        out: Path
        for out in rerecord(profile_name):
            print("wrote", out.relative_to(ROOT))
        return
    dump: str
    name: str
    dump, profile_name, name = opts.args
    try:
        print_promoted(promote(Path(dump), profile_name, name))
    except ValueError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
