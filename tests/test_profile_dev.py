"""Profile development: capture mode in the scraper, the screen/selector check (igprofiles.screens),
and devtools/new_profile.py (scaffold, preflight, baseline commands, check, promote, validate). docker and
sudo are tests/dockerhost.py's stand-ins and new profiles land in a scratch directory: nothing here runs
docker, touches a device or writes into app/igprofiles."""

import io
import json
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

import igprofiles
import pytest
from devtools import new_profile, promote_dump
from igprofiles import screens
from igprofiles.base import Selectors
from instadroid import config, db, diagnostics, scrape, versioning
from lxml import etree
from PIL import Image

from tests.deviceflows import feed_device, following_list_screen, home_screen
from tests.dockerhost import SUDO_DOCKER, DockerHost
from tests.fakedevice import FakeDevice, hierarchy, node
from tests.profilecli import HostChanges, host_state
from tests.support import FEED_445_XML, V424, dump_stems

pytestmark: pytest.MarkDecorator = pytest.mark.usefixtures("fast_offline")

FEED_XML: str = FEED_445_XML


# --- igprofiles.screens --------------------------------------------------------------------------


def test_every_selector_key_belongs_to_a_screen_or_is_situational() -> None:
    placed: set[str] = {k for s in screens.SCREENS.values() for k in (*s.required, *s.optional)} | set(
        screens.SITUATIONAL
    )
    name: str
    for name in igprofiles.available():
        keys: set[str] = set(igprofiles.load(name).selectors)
        assert keys <= placed, f"{name}: place {keys - placed} in igprofiles/screens.py"
    assert placed <= set(V424.selectors), (
        f"screens.py names keys no profile has: {placed - set(V424.selectors)}"
    )


def test_the_recorded_v445_feed_has_every_required_feed_key() -> None:
    result: screens.ScreenCheck = screens.check_screen(FEED_XML, "feed", V424.selectors)
    assert result.ok and not result.missing_required
    assert {"share_id", "header_desc", "caption_class"} <= set(result.matched)


def test_a_moved_resource_id_is_reported_missing() -> None:
    moved: str = FEED_XML.replace("row_feed_button_share", "row_feed_share_button")
    assert screens.check_screen(moved, "feed", V424.selectors).missing_required == ["share_id"]


def test_a_popup_only_dump_looks_empty() -> None:
    popup: str = hierarchy(node("context_menu", bounds=(0, 1000, 1080, 1022)))
    result: screens.ScreenCheck = screens.check_screen(popup, "feed", V424.selectors)
    assert result.looks_empty and not result.ok


@pytest.mark.parametrize(
    ("name", "screen"),
    [
        ("last", "feed"),
        ("empty_feed1", "feed"),
        ("feed_switch", "feed"),
        ("feed_switch_menu2", "feed_switch_menu"),
        ("home_feed_open", "home_feed"),
        ("following_list_profile0", "profile"),
        ("following_list_first", "following_list"),
        ("story_some.user", "story_viewer"),
        ("share_sheet", "share_sheet"),
        ("login", "login"),
        ("manual", None),
    ],
)
def test_screen_of_dump(name: str, screen: str | None) -> None:
    assert screens.screen_of_dump(name) == screen


def test_capture_file_names_read_back_as_their_screen() -> None:
    name: str = diagnostics.dump_stem(4, "feed_switch_menu", True) + diagnostics.HIERARCHY_SUFFIX
    assert name == "004-feed_switch_menu-fail_hierarchy.xml"
    assert diagnostics.parse_dump_name(name) == ("feed_switch_menu", True)
    assert diagnostics.parse_dump_name("001-feed_hierarchy.xml") == ("feed", False)
    assert diagnostics.parse_dump_name("last_hierarchy.xml") is None  # a plain debug dump
    assert diagnostics.parse_dump_name("001-feed_screen.jpg") is None


def test_key_matching_follows_the_scrapers_comparisons() -> None:
    xml: str = hierarchy(
        node("feed_tab"),
        node(desc="Turn sound on"),
        node(text="Password"),
        node(cls="com.instagram.ui.widget.textview.IgTextLayoutView", text="user hi… more"),
    )
    nodes: list[etree._Element] = list(etree.fromstring(xml.encode()).iter("node"))
    s: Selectors = V424.selectors
    assert screens.key_matches("home_tab_id", s["home_tab_id"], nodes)
    assert not screens.key_matches("profile_tab_id", s["profile_tab_id"], nodes)
    assert screens.key_matches("mute_toggle_desc_prefix", s["mute_toggle_desc_prefix"], nodes)
    assert screens.key_matches("login_password_hints", s["login_password_hints"], nodes)
    assert screens.key_matches("caption_class", s["caption_class"], nodes)
    assert screens.key_matches("caption_more_suffix", s["caption_more_suffix"], nodes)  # search, not match
    assert screens.key_matches("alt_kind", s["alt_kind"], nodes) is None


# --- capture mode --------------------------------------------------------------------------------


@pytest.fixture
def capture_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out: Path = tmp_path / "capture"
    monkeypatch.setattr(config, "PROFILE_CAPTURE_DIR", str(out))
    return out


def test_capture_is_off_by_default(tmp_path: Path) -> None:
    diagnostics.capture_screen(FakeDevice({"a": FEED_XML}, "a"), "feed")
    assert not list(tmp_path.rglob("*_hierarchy.xml"))


def test_capture_numbers_screens_caps_each_and_always_keeps_failures(
    capture_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "CAPTURE_PER_SCREEN", 2)
    d: FakeDevice = FakeDevice({"a": FEED_XML}, "a")

    def screenshot() -> Image.Image:
        return Image.new("RGB", (8, 8))  # the names are under test, not the pictures

    d.screenshot = screenshot
    for _ in range(3):
        diagnostics.capture_screen(d, "feed")
    diagnostics.capture_screen(d, "share_sheet")
    diagnostics.dump_debug(d, "empty_feed0")  # a failure dump lands in the capture too, past the cap
    assert dump_stems(capture_dir) == ["001-feed", "002-feed", "003-share_sheet", "004-feed-fail"]
    assert (capture_dir / "001-feed_screen.jpg").exists()
    assert (capture_dir / "001-feed_hierarchy.xml").read_text() == FEED_XML


def test_a_capture_failure_never_breaks_the_run(capture_dir: Path) -> None:
    capture_dir.write_text("a file where the directory should be")
    diagnostics.capture_screen(FakeDevice({"a": FEED_XML}, "a"), "feed")  # logs, doesn't raise


def test_a_scrape_run_in_capture_mode_saves_every_screen_it_visits(
    con: sqlite3.Connection, schema_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain: scrape.RunStats = scrape.scrape_once(feed_device(), con)
    capture_dir: Path = tmp_path / "capture"
    monkeypatch.setattr(config, "PROFILE_CAPTURE_DIR", str(capture_dir))
    monkeypatch.setattr(config, "CAPTURE_PER_SCREEN", 1)  # every screen once is all this needs
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "captured.sqlite"))
    monkeypatch.setattr(config, "MEDIA_DIR", tmp_path / "captured-media")
    shutil.copyfile(schema_template, tmp_path / "captured.sqlite")
    stats: scrape.RunStats = scrape.scrape_once(feed_device(), db.db_init())
    assert stats == plain and stats["new"] == 3  # capturing doesn't change the run
    captured: set[str] = {name.split("-")[1] for name in dump_stems(capture_dir)}
    assert {
        "feed_switch_menu",
        "following_feed",
        "home_feed",
        "story_viewer",
        "share_sheet",
        "feed",
    } <= captured
    reports: list[new_profile.DumpReport] = new_profile.check_dumps(V424, capture_dir)
    feed: list[new_profile.DumpReport] = [r for r in reports if r.screen == "feed"]
    assert feed and all(r.check.ok for r in feed)
    assert all(r.check.ok for r in reports if not r.failure)
    # The fake's no-clipboard share sheet has no Copy link: exactly the dump a real failure leaves.
    assert all(r.check.missing_required == ["copy_link_desc"] for r in reports if r.failure)


# --- builds and forks --------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["444", "v444", "444.0.0", "latest", "423.0.0.1.2"])
def test_parse_version_wants_a_full_supported_build(version: str) -> None:
    with pytest.raises(ValueError):
        new_profile.parse_version(version)


def test_a_build_runs_under_the_profile_covering_it() -> None:
    assert new_profile.covering_profile("444.0.0.46.85").name == igprofiles.covering(444)


def test_a_build_below_the_floor_is_only_evaluated_on_request() -> None:
    with pytest.raises(ValueError, match="below the supported floor"):
        new_profile.covering_profile("423.0.0.47.66")
    assert new_profile.covering_profile("423.0.0.47.66", below_floor=True).name == igprofiles.available()[0]
    assert new_profile.dev_dir("423.0.0.47.66").name == "423"
    with pytest.raises(ValueError, match="below the supported floor"):
        new_profile.validate("423.0.0.47.66")  # validating stays within the floor


def test_a_build_no_profile_covers_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(igprofiles, "available", lambda: ["v450"])
    with pytest.raises(ValueError, match="no profile covers Instagram 445: the oldest is v450"):
        new_profile.covering_profile("445.0.0.45.83")


# Tests fork a hypothetical v499 into conftest's scratch_profiles, far above every validated build: no real
# profile covers it but the root, v424.


def test_fork_creates_an_empty_profile_subclassing_the_covering_one(scratch_profiles: Path) -> None:
    path: Path = new_profile.fork("499.0.0.34.72", today=date(2026, 9, 14))
    assert path == scratch_profiles / "v499"
    profile: igprofiles.BaseProfile = igprofiles.load("v499")
    assert (profile.major, profile.validated) == (499, ())
    assert isinstance(profile, type(V424))
    assert profile.selectors == V424.selectors and profile.selectors is not V424.selectors
    parent: igprofiles.BaseProfile | None = profile.parent
    assert parent is not None and parent.name == "v424"
    assert new_profile.covering_profile("499.0.0.34.72").name == "v499"  # it now covers 499
    assert not versioning.unknown_hooks(profile)
    assert "2026-09-14" in (path / "__init__.py").read_text()
    with pytest.raises(ValueError, match="already exists"):
        new_profile.fork("499.0.0.34.72")


@pytest.mark.usefixtures("scratch_profiles")
def test_fork_refuses_to_take_over_builds_validated_with_the_parent() -> None:
    newest: str = igprofiles.newest_build("v424") or ""
    with pytest.raises(ValueError, match=f"validated builds at or above {igprofiles.major_of(newest)}"):
        new_profile.fork(newest)
    with pytest.raises(ValueError, match="v424 already exists"):
        new_profile.fork("424.0.0.49.64")


@pytest.mark.usefixtures("scratch_profiles")
def test_a_forked_profile_without_builds_runs_with_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    new_profile.fork("499.0.0.34.72")
    monkeypatch.setattr(config, "IG_PROFILE", "")
    versioning.activate_profile("499.0.0.34.72")
    assert versioning.PROFILE.name == "v499"
    assert versioning.PROFILE_WARNING == (
        "Instagram 499.0.0.34.72 hasn't been validated with profile v499 (newest validated: none yet; see"
        " docs/PROFILES.md)"
    )


def test_fork_refuses_to_overwrite_a_directory_already_there(tmp_path: Path) -> None:
    target: Path = tmp_path / "v499"
    target.mkdir()
    with pytest.raises(ValueError, match=re.escape(f"{target} already exists")):
        new_profile.fork("499.0.0.34.72", root=tmp_path)
    assert not list(target.iterdir())


def test_main_fork_reports_the_new_profile(
    scratch_profiles: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(new_profile, "ROOT", tmp_path)
    assert new_profile.main(["fork", "499.0.0.34.72"]) == 0
    assert capsys.readouterr().out == (
        "created igprofiles/v499; override what drifted, then `check 499.0.0.34.72` again\n"
    )
    assert (scratch_profiles / "v499" / "selectors.py").exists()


def test_add_validated_keeps_one_sorted_tuple(tmp_path: Path) -> None:
    init: Path = tmp_path / "__init__.py"
    init.write_text(
        "class Profile(Base):\n    major: int = 499\n    selectors: Selectors = SELECTORS\n    notes: str = 'x'\n"
    )
    new_profile.add_validated(init, "499.0.0.40.1")  # no tuple yet: added after selectors
    new_profile.add_validated(init, "499.0.0.9.2")
    new_profile.add_validated(init, "499.0.0.40.1")  # already there
    assert init.read_text() == (
        "class Profile(Base):\n    major: int = 499\n    selectors: Selectors = SELECTORS\n"
        '    validated: tuple[str, ...] = (\n        "499.0.0.9.2",\n        "499.0.0.40.1",\n    )\n'
        "    notes: str = 'x'\n"
    )


def test_add_validated_extends_the_root_profile(tmp_path: Path) -> None:
    init: Path = tmp_path / "__init__.py"
    init.write_text((igprofiles.profile_dir("v424") / "__init__.py").read_text())
    new_profile.add_validated(init, "499.0.0.50.1")
    assert '",\n        "499.0.0.50.1",\n    )\n' in init.read_text()


def test_add_validated_needs_a_class_to_add_to(tmp_path: Path) -> None:
    init: Path = tmp_path / "__init__.py"
    init.write_text("class Profile(Base):\n    major = 499\n")
    with pytest.raises(ValueError, match="no `validated` or `selectors` line"):
        new_profile.add_validated(init, "499.0.0.40.1")
    assert init.read_text() == "class Profile(Base):\n    major = 499\n"


# --- baseline ------------------------------------------------------------------------------------


def test_baseline_runs_the_working_tree_against_a_scratch_database() -> None:
    env: dict[str, str] = new_profile.baseline_env("444.0.0.46.85", scrolls=5, stories=2)
    assert env["IG_PROFILE"] == ""  # whichever profile covers the build
    assert env["PROFILE_CAPTURE_DIR"] == "/debug/profile-dev/444/dumps"
    assert env["DB_PATH"] == "/debug/profile-dev/444/posts.sqlite"
    assert env["MEDIA_DIR"] == "/debug/profile-dev/444/media"
    assert (env["MAX_SCROLLS"], env["MAX_STORIES_PER_RUN"], env["FOLLOWING_REFRESH_DAYS"]) == ("5", "2", "0")
    assert env["READER_REFRESH_URLS"] == env["READER_REFRESH_URLS_FILE"] == ""
    cmd: list[str] = new_profile.compose_run(["once"], env, root=Path("/repo"))
    assert cmd[:7] == ["docker", "compose", "--project-directory", "/repo", "run", "--rm", "--no-deps"]
    assert cmd[cmd.index("-v") + 1] == "/repo/app:/app:ro"
    assert "IG_PROFILE=" in cmd and cmd[-4:] == ["app", "python", "scraper.py", "once"]
    through_sudo: list[str] = new_profile.compose_run(["once"], env, root=Path("/repo"), docker=SUDO_DOCKER)
    assert through_sudo == [*SUDO_DOCKER, *cmd[1:]]


@pytest.mark.parametrize(
    ("text", "used", "limit"),
    [
        ("1.03GiB / 3GiB", int(1.03 * 1024**3), 3 * 1024**3),
        ("745.7MiB / 3GiB", int(745.7 * 1024**2), 3 * 1024**3),
    ],
)
def test_parse_mem_usage(text: str, used: int, limit: int) -> None:
    assert new_profile.parse_mem_usage(text) == (used, limit)


def test_parse_mem_usage_rejects_what_it_cannot_read() -> None:
    with pytest.raises(ValueError, match="unrecognized docker stats memory usage"):
        new_profile.parse_mem_usage("-- / --")


def test_host_available_mib() -> None:
    assert new_profile.host_available_mib("MemTotal: 64000000 kB\nMemAvailable:   4194304 kB\n") == 4096


def test_read_host_state_without_a_daemon_or_meminfo(
    docker_host: DockerHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker_host.stage(security=None, redroid_running=False)
    monkeypatch.setattr(new_profile, "MEMINFO", tmp_path / "missing")  # no /proc/meminfo outside Linux
    state: new_profile.HostState = new_profile.read_host_state()
    assert state == new_profile.HostState(
        redroid_running=False, app_running=False, redroid_mem="", host_available_mib=0
    )


def test_preflight_passes_with_headroom_and_the_scraper_stopped() -> None:
    assert new_profile.preflight_problems(host_state()) == []


@pytest.mark.parametrize(
    ("kw", "problem"),
    [
        ({"redroid_running": False, "redroid_mem": ""}, "redroid isn't running"),
        ({"app_running": True}, "docker compose stop app"),
        ({"redroid_mem": "2.1GiB / 3GiB"}, "force-stop Instagram"),
        ({"redroid_mem": ""}, "couldn't read redroid's memory"),
        ({"host_available_mib": 1500}, "the host has 1500 MiB available"),
    ],
)
def test_preflight_refuses(kw: HostChanges, problem: str) -> None:
    problems: list[str] = new_profile.preflight_problems(host_state(**kw))
    assert any(problem in p for p in problems), problems


def test_an_install_alone_skips_the_memory_checks() -> None:
    assert new_profile.preflight_problems(host_state(redroid_mem="2.9GiB / 3GiB"), memory=False) == []


def test_baseline_stops_before_touching_the_device_when_preflight_fails(
    ready_baseline: DockerHost, capsys: pytest.CaptureFixture[str]
) -> None:
    ready_baseline.stage(app_running=True)
    assert new_profile.baseline("445.0.0.45.83", yes=True) == 1
    assert "docker compose stop app" in capsys.readouterr().out
    assert ready_baseline.compose_calls() == []


def test_baseline_asks_first(ready_baseline: DockerHost, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    assert new_profile.baseline("445.0.0.45.83") == 1
    assert ready_baseline.compose_calls() == []


@pytest.mark.parametrize(("answer", "confirmed"), [("y", True), (" Yes ", True), ("", False), ("no", False)])
def test_confirm_reads_a_yes(monkeypatch: pytest.MonkeyPatch, answer: str, confirmed: bool) -> None:
    prompts: list[str] = []

    def fake_input(prompt: object = "") -> str:
        prompts.append(str(prompt))
        return answer

    monkeypatch.setattr("builtins.input", fake_input)
    assert new_profile._confirm("Drive the device now?") is confirmed
    assert prompts == ["Drive the device now? [y/N] "]


def test_baseline_installs_runs_and_checks(
    ready_baseline: DockerHost, dev_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert new_profile.baseline("445.0.0.45.83", yes=True) == 0
    commands: list[list[str]] = ready_baseline.compose_calls()
    assert [c[c.index("scraper.py") + 1 :] for c in commands] == [["install", "445.0.0.45.83"], ["once"]]
    assert (dev_dirs / "445" / "dumps").is_dir()
    assert "scraper.py install 445.0.0.45.83" in (dev_dirs / "445" / "baseline.log").read_text()
    out: str = capsys.readouterr().out
    assert "No captured screens" in out and "new-profile restore" in out


def test_baseline_stops_when_the_install_fails(
    ready_baseline: DockerHost, capsys: pytest.CaptureFixture[str]
) -> None:
    ready_baseline.stage(compose_exit=1)
    assert new_profile.baseline("445.0.0.45.83", yes=True) == 1
    commands: list[list[str]] = ready_baseline.compose_calls()
    assert [c[-2:] for c in commands] == [["install", "445.0.0.45.83"]]  # no run after a failed install
    assert f"install failed; see {new_profile.DEV_SUBDIR}/445/baseline.log" in capsys.readouterr().out


def test_restore_needs_a_default_build(
    docker_host: DockerHost, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_build(profile: str | None = None) -> str | None:
        return None

    monkeypatch.setattr(igprofiles, "default_build", no_build)
    assert new_profile.restore(yes=True) == 1
    assert "no default build" in capsys.readouterr().out
    assert docker_host.compose_calls() == []


# --- check, promote, validate --------------------------------------------------------------------


def _dumps(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stem: str
    xml: str
    for stem, xml in files.items():
        (directory / f"{stem}_hierarchy.xml").write_text(xml)
    return directory


def test_check_report_flags_drift_popups_and_uncaptured_screens(tmp_path: Path) -> None:
    dumps: Path = _dumps(
        tmp_path,
        {
            "001-feed": FEED_XML,
            "002-feed": FEED_XML.replace("row_feed_button_share", "moved"),
            "003-feed_switch_menu-fail": hierarchy(node("context_menu")),
        },
    )
    reports: list[new_profile.DumpReport] = new_profile.check_dumps(V424, dumps)
    assert [(r.screen, r.failure, r.check.ok) for r in reports] == [
        ("feed", False, True),
        ("feed", False, False),
        ("feed_switch_menu", True, False),
    ]
    assert reports[0].parsed.startswith("2 post(s)")
    text: str = new_profile.render_report("445.0.0.45.83", V424, reports, None)
    assert text.startswith("# Instagram 445.0.0.45.83 check (profile v424)")
    assert "| 002-feed | feed | ⚠ selectors missing | `share_id` |" in text
    assert "almost no Instagram UI" in text and "(failure dump)" in text
    assert "- **feed** (2 dump(s)): all required keys matched" in text  # share_id matched in 001
    assert "- **story_viewer**: not captured" in text


@pytest.mark.usefixtures("scratch_profiles")
def test_check_compares_parsing_with_the_parent_when_it_differs(tmp_path: Path) -> None:
    path: Path = new_profile.fork("499.0.0.34.72")
    (path / "selectors.py").write_text(
        (path / "selectors.py").read_text() + 'SELECTORS["share_id"] = "row_feed_share_button"\n'
    )
    profile: igprofiles.BaseProfile = igprofiles.load("v499")
    report: new_profile.DumpReport = new_profile.check_dumps(
        profile, _dumps(tmp_path / "d", {"001-feed": FEED_XML})
    )[0]
    assert report.check.missing_required == ["share_id"]
    assert report.parsed_parent and report.parsed != report.parsed_parent


def _record_run(
    db_path: Path,
    template: Path,
    ig_version: str = "499.0.0.34.72",
    error: str | None = None,
    new_posts: int = 3,
    warning: str | None = None,
    mem_peak_mb: int | None = None,
) -> None:
    """A run recorded in a baseline's database at `db_path`, the scraper's own schema (copied from
    conftest's `schema_template` the first time), with one new story."""
    if not db_path.exists():
        shutil.copyfile(template, db_path)
    con: sqlite3.Connection
    at: str = "2026-09-14T12:00:00+00:00"
    with closing(sqlite3.connect(db_path)) as con:
        db.record_run(
            con, at, at, new_posts, error, {"ig_version": ig_version},
            new_stories=1, warning=warning, mem_peak_mb=mem_peak_mb,
        )  # fmt: skip


def test_run_summary_is_none_without_a_recorded_run(tmp_path: Path, schema_template: Path) -> None:
    db_path: Path = tmp_path / "posts.sqlite"
    assert new_profile.run_summary(db_path) is None  # no database at all
    db_path.touch()
    assert new_profile.run_summary(db_path) is None  # an empty database: no runs table
    shutil.copyfile(schema_template, db_path)
    assert new_profile.run_summary(db_path) is None  # a runs table with no rows


def test_check_report_describes_the_latest_baseline_run(tmp_path: Path, schema_template: Path) -> None:
    db_path: Path = tmp_path / "posts.sqlite"
    _record_run(
        db_path,
        schema_template,
        ig_version="445.0.0.45.83",
        error="DeviceNotReady('could not bring com.instagram.android to the foreground')",
        warning="memory guard stopped the run at 90%",
        mem_peak_mb=1800,
    )
    run: new_profile.RunSummary | None = new_profile.run_summary(db_path)
    assert run is not None and run.mem_peak_mb == 1800
    text: str = new_profile.render_report("499.0.0.34.72", V424, [], run)
    assert "Latest baseline run: Instagram 445.0.0.45.83, error: `DeviceNotReady" in text
    assert "3 new post(s), 1 new stor(ies), peak 1800 MiB." in text
    assert "Run warning: memory guard stopped the run at 90%" in text
    assert "**The run scraped Instagram 445.0.0.45.83, not 499.0.0.34.72.**" in text
    assert text.endswith("No captured screens. Run `new-profile baseline` first.\n")
    _record_run(db_path, schema_template)  # a clean run of the right build
    text = new_profile.render_report("499.0.0.34.72", V424, [], new_profile.run_summary(db_path))
    assert "no error" in text and "Run warning" not in text and "not 499.0.0.34.72" not in text


def test_validating_a_build_records_it_and_its_fixtures_with_the_covering_profile(
    scratch_profiles: Path, dev_dirs: Path, schema_template: Path
) -> None:
    new_profile.fork("499.0.0.34.72")
    profile: igprofiles.BaseProfile = igprofiles.load("v499")
    build: str = "499.0.0.34.72"
    problems: list[str] = new_profile.validation_problems(profile, build, None)
    assert any("no replay fixtures for 499" in p for p in problems) and any(
        "no baseline run" in p for p in problems
    )

    dev: Path = dev_dirs / "499"
    _dumps(dev / "dumps", {"001-feed": FEED_XML, "002-feed": FEED_XML})
    assert new_profile.promote(build) == 0
    fixtures: Path = scratch_profiles / "v499" / "fixtures"
    assert (fixtures / "feed_499.xml").exists() and (fixtures / "feed_499.expected.json").exists()

    db_path: Path = dev / "posts.sqlite"
    _record_run(db_path, schema_template, ig_version="499.0.0.1.1", new_posts=0, error="DeviceNotReady('x')")
    problems = new_profile.validation_problems(profile, build, new_profile.run_summary(db_path))
    assert any("scraped Instagram 499.0.0.1.1, not 499.0.0.34.72" in p for p in problems)
    assert any("failed" in p for p in problems) and any("no posts" in p for p in problems)

    _record_run(db_path, schema_template)
    assert new_profile.validation_problems(profile, build, new_profile.run_summary(db_path)) == []
    assert new_profile.validate(build) == 0
    assert (
        '    validated: tuple[str, ...] = (\n        "499.0.0.34.72",\n    )'
        in (scratch_profiles / "v499" / "__init__.py").read_text()
    )


@pytest.mark.usefixtures("dev_dirs")
def test_validate_lists_what_is_still_missing(
    scratch_profiles: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new_profile.fork("499.0.0.34.72")
    assert new_profile.validate("499.0.0.34.72") == 1
    out: str = capsys.readouterr().out
    assert "can't be marked validated with v499 yet:" in out
    assert "  - no replay fixtures for 499" in out and "  - no baseline run recorded" in out
    assert "validated: tuple[str, ...] = ()" in (scratch_profiles / "v499" / "__init__.py").read_text()


def test_promote_skips_screens_without_a_clean_capture(tmp_path: Path) -> None:
    empty_feed: str = hierarchy(
        node("android:id/list"), node("row_feed_profile_header"), node("row_feed_button_share")
    )
    reports: list[new_profile.DumpReport] = new_profile.check_dumps(
        V424, _dumps(tmp_path, {"001-feed": empty_feed, "002-home_feed-fail": FEED_XML})
    )
    assert new_profile.pick_fixtures(reports) == {}


# --- promote_dump --------------------------------------------------------------------------------


def _write_fixture(directory: Path, name: str, xml: str, recorded: str | None = None) -> Path:
    """A fixture pair in `directory`: the dump and its .expected.json (what parses now, unless given)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.xml").write_text(xml)
    expected: Path = directory / f"{name}.expected.json"
    expected.write_text(recorded if recorded is not None else json.dumps(promote_dump.expected(xml)))
    return expected


def test_fixture_problems_catch_a_changed_parse_and_a_missing_screen_key(tmp_path: Path) -> None:
    stale: Path = _write_fixture(
        tmp_path, "feed_445", FEED_XML, '{"posts": [], "story_tray": [], "following_list": []}'
    )
    assert promote_dump.fixture_problems(V424, stale) == [
        "feed_445.expected.json no longer parses as recorded (re-record with promote-dump --update)"
    ]
    moved: Path = _write_fixture(
        tmp_path / "moved", "feed_445", FEED_XML.replace("row_feed_button_share", "x")
    )
    assert promote_dump.fixture_problems(V424, moved) == [
        "fixture feed_445.xml is missing required keys share_id"
    ]
    assert promote_dump.fixture_problems(V424, _write_fixture(tmp_path / "ok", "feed_445", FEED_XML)) == []


def test_pseudonymize_catches_names_no_parser_returns() -> None:
    xml: str = hierarchy(
        node("reels_tray_container", children=[node(desc="me.myself's story, 0 of 24, Unseen.")]),
        node("row_feed_profile_header", desc="suggested.acct posted a video in Some Cafe 5 days ago"),
        node(cls="android.widget.Button", desc="Follow Freddie Mercury"),
        node(desc="suggested.acct and 3 others"),
        node(cls="android.widget.Button", desc="@a_friend"),
        node(desc="Profile picture of other.person"),
        node(cls="android.widget.EditText", hint="Add a comment for other.person..."),
        node("secondary_label", text=" Big Band · Some Song"),
        node(cls="android.widget.Button", desc="collab.shop and other.person"),
        node("clips_video_container", desc="Reel by Zed Q, 82 likes, 17 comments, 2 hours ago"),
        node(desc="_note.writer_ shared a note: feeling great"),
        node("action_bar_title", cls="android.widget.TextView", text="own.account"),
        node("follow_list_subtitle", cls="android.widget.TextView", text="Listed Person ✨"),
        node(cls="android.widget.Button", desc="Message Listed Person ✨"),
        node(cls="android.widget.TextView", text="1,234 followers"),
    )
    clean: str = promote_dump.pseudonymize(xml)
    name: str
    for name in (
        "me.myself",
        "suggested.acct",
        "Freddie Mercury",
        "Some Cafe",
        "a_friend",
        "other.person",
        "Big Band",
        "Some Song",
        "Zed Q",
        "_note.writer_",
        "feeling great",
        "own.account",
        "Listed Person",
        "1,234",
    ):
        assert name not in clean, name
    assert "Follow Display 1" in clean and "@user" in clean and "Reel by Display 2," in clean


def test_pseudonymize_covers_the_story_tray_and_the_following_list() -> None:
    tray: str = promote_dump.pseudonymize(home_screen())
    assert not re.search(r"\b(alice|bob|carol)\b", tray) and "user1's story" in tray
    rows: str = promote_dump.pseudonymize(following_list_screen(["some.one", "some.other"]))
    assert "some.one" not in rows and "some.other" not in rows
    assert "user1" in rows and "user2" in rows


def test_pseudonymize_leaves_a_screen_with_no_names_as_it_is() -> None:
    assert 'text="Home"' in promote_dump.pseudonymize(hierarchy(node(text="Home")))


def test_promote_writes_nothing_when_scrubbing_changes_the_parse(
    scratch_profiles: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def scrub_everything(root: etree._Element, names: dict[str, str]) -> None:
        child: etree._Element
        for child in list(root):
            root.remove(child)

    monkeypatch.setattr(promote_dump, "_scrub", scrub_everything)
    new_profile.fork("499.0.0.34.72")
    dump: Path = tmp_path / "001-feed_hierarchy.xml"
    dump.write_text(FEED_XML)
    with pytest.raises(ValueError, match="changed what the parsers find; not writing a fixture"):
        promote_dump.promote(dump, "v499", "feed_499")
    assert not (scratch_profiles / "v499" / "fixtures").exists()


def test_rerecord_rewrites_every_fixture_expectation(scratch_profiles: Path) -> None:
    new_profile.fork("499.0.0.34.72")  # parses as v424 does: nothing changed yet
    fixtures: Path = scratch_profiles / "v499" / "fixtures"
    stale: Path = _write_fixture(fixtures, "feed_445", FEED_XML, "{}")
    _write_fixture(fixtures, "feed_444", FEED_XML, "{}")
    assert promote_dump.rerecord("v499") == [fixtures / "feed_444.expected.json", stale]
    assert stale.read_text() == (igprofiles.fixtures_dir("v424") / "feed_445.expected.json").read_text()
