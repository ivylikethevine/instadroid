# Testing

The test tiers, how to run each, the fixtures they use, and which of them CI runs.
[CONTRIBUTING.md](CONTRIBUTING.md#development-setup) has the setup and the full list of checks to run
before a pull request; this page is the reference behind the tests themselves.

## Contents

- [Tier 1: unit tests and coverage](#tier-1-unit-tests-and-coverage)
- [Tier 2: static contracts](#tier-2-static-contracts)
- [Tier 3: fixture replay](#tier-3-fixture-replay)
- [Tier 4: real-device runs](#tier-4-real-device-runs)
- [Fixtures](#fixtures)
- [What CI runs](#what-ci-runs)
- [Fuzzing](#fuzzing)

## Tier 1: unit tests and coverage

```bash
scripts/check.sh test                        # what CI runs: the suite with coverage, against the floor
scripts/check.sh test -- -k replay           # the same, passing arguments on to pytest
mkdir -p local                               # by hand: coverage keeps its data file there
pytest -q                                    # parser, feed, and device-flow tests; temp SQLite db
pytest -q --cov --cov-report=term-missing    # with coverage; fails under the floor
```

`scripts/check.sh`'s `test` and `python` groups together cover this page's tiers 1 to
3 (`--fast` runs both), and [CONTRIBUTING.md](CONTRIBUTING.md#development-setup) lists the rest.

Hermetic: no emulator, no Instagram account, no network. The device-driving code (login, feed
navigation, share sheet, carousels, stories, the scrape loop) runs against `tests/fakedevice.py`, the
adb CLI against `tests/fakeadb.py`, `docker` and `sudo` against `tests/dockerhost.py`'s stand-ins,
the feed server against FastAPI's test client (`tests/feedclient.py`), and every database is a
temporary SQLite file.

**The coverage floor is 100%**, `fail_under` in `pyproject.toml`'s `[tool.coverage.report]`, measured
over `app/`. pytest-cov enforces it, so a run under the floor fails. The README's coverage badge is
the figure from the latest green push to `main`, measured by `.github/workflows/coverage.yml` and
served by `pages.yml`; the badge turns bright green at that same `fail_under`.

`tests/conftest.py` holds the autouse fixtures every test gets:

- `profile_v424` pins the root profile, `v424`, so the suite as a whole is the `v424` regression
  suite unless a test selects another;
- `fake_adb` answers the adb CLI (the boot wait, the failure logcat, the install and the login backup)
  with `tests/fakeadb.py`, since on a developer host the real one could reach a live redroid; a test
  marked `real_adb` keeps the real CLI. It also leaves the device tuned;
- `isolated_settings` puts database backups and the poll loop's control files in throwaway
  directories, blanks `ALERT_URL`, `HEARTBEAT_URL`, `FEED_TOKEN` and `FEED_TOKEN_FILE`, keeps capture
  mode off, and turns the permalink backfill and the snapshot check off, whatever the environment says;
  their own tests turn them back on;
- `close_databases` closes every connection `db_init()` opened at the test's teardown, rather than
  leaving it to garbage collection and a `ResourceWarning`.

The rest are opt-in: `fast_offline`, the device-flow setup (paths under `tmp_path`, test credentials,
and no pauses: a sleep moves `time.time()` on instead of waiting); `con`, a fresh database with the
scraper's schema (a copy of one `db_init()` built once per session), in `db_paths`' layout, which a
migration test uses alone; `scraper_app`, the feed server over `con`'s database; `poll_window`, a
fixed poll interval and retry schedule; `docker_host`, the `docker` and `sudo` stand-ins first on
`PATH`, answering from state a test stages; `dev_dirs` and `ready_baseline`, `new-profile`'s working
folders under `tmp_path` and a host that passes the baseline's checks; and `scratch_profiles`, a
throwaway profile package root a test can write profiles into. `tests/feedclient.py`'s `make_app()`
builds the feed server over a hand-written older schema instead.

## Tier 2: static contracts

```bash
scripts/check.sh python    # all four, as CI's lint job runs them
ruff check . && ruff format --check .
basedpyright
lint-imports
constricter app tests .github/scripts
```

These run over `app/` and `tests/` alike and are part of the test contract, not just style:

- **Typing.** basedpyright strict with `reportAny`, plus ruff's `ANN` rules, so no value typed `Any`
  gets through, and [constricter](https://github.com/ivylikethevine/python-constricter) at its
  strictest level for the rule that every variable is annotated, which ruff doesn't have.
  `tests/test_typing_policy.py` catches the suppression comments the linters can't forbid on their
  own. The rules are in
  [CONTRIBUTING.md](CONTRIBUTING.md#typing-and-coverage).
- **Import boundaries.** import-linter's contracts in `pyproject.toml`: the feed server doesn't import
  the scraper, the scraper doesn't import the feed server, `shared` imports neither, profiles don't
  import the scraper code they configure, and `instadroid.parsing` stays pure (no device, network or
  database code), which is what the replay tests rely on. See
  [ARCHITECTURE.md](ARCHITECTURE.md#component-map).
- **Profiles.** `tests/test_profiles.py` checks every profile directory automatically:
  `test_every_profile_meets_the_contract` requires every selector key the root profile has, no
  override that matches no `@versioned` function, and every validated build to be one its profile
  covers, and every profile but the lowest must differ from its parent.
- **The OpenAPI spec.** `tests/test_scripts_cli.py` runs `export-openapi --check`, so the suite fails
  until `docs/openapi.json` is regenerated after a route change.

## Tier 3: fixture replay

```bash
pytest -q tests/test_replay.py
promote-dump --update v424    # after an intentional parser or selector change: re-record expectations
```

`tests/test_replay.py` parses every recorded screen under `app/igprofiles/<profile>/fixtures/` with
that profile and compares the result with its `.expected.json`, and checks each still has its
screen's required selector keys (`app/igprofiles/screens.py`). A fixture gets there only through
`promote-dump` (below). This is how an older Instagram version keeps passing after a change made for
a newer one.

A whole run can be recorded and replayed too. With `RECORD_DIR` set, the scraper writes a tape
(`app/instadroid/recording.py`): each screen it looked at and the taps, key presses and swipes that
led from one to the next. `tests/replaydevice.py` plays a tape back as a device: the navigation code
runs against the recorded screens, an action that matches the tape moves to the screen it led to, and
any other action is kept as a divergence for the test to assert on. `tests/test_recording.py` records
a `fakedevice` run and replays it; `scripts/scratch/replay_tape.py` replays a tape of a real run offline. No
real tape is committed: one holds real accounts, captions and links, and has no pseudonymizer yet
([ROADMAP.md](ROADMAP.md)).

## Tier 4: real-device runs

Never run by CI, and never unattended. A real redroid container and a real Instagram account are
needed, so read [CONTRIBUTING.md](CONTRIBUTING.md#running-against-a-real-device) first; agents also
follow [CLAUDE.md](https://github.com/ivylikethevine/instadroid/blob/main/CLAUDE.md#hard-constraints)
and ask before starting one.

- **A manual scrape**, kept short: `MAX_SCROLLS=5 MAX_STORIES_PER_RUN=2` with
  `docker compose exec app python scraper.py once`, after checking `docker stats` headroom and
  force-stopping Instagram.
- **A new Instagram build: the `new-profile` flow.** `new-profile baseline <build>` installs the build
  and does one capped capture-mode run on a scratch database, refusing to start while the `app`
  service runs or memory headroom is short. `check` lists the selector keys each captured screen is
  missing, `fork` creates a profile only when something drifted, `promote` scrubs the captures into
  fixtures, `validate` records the build as validated, and `restore` reinstalls the default build.
  [PROFILES.md](PROFILES.md#adding-a-version) walks through every step.

Every dated device run, with its caps, result and peak memory, goes in [RUNS.md](RUNS.md), and a
new image and build pair in [COMPATIBILITY.md](COMPATIBILITY.md).

## Fixtures

No real account data is used in any fixture.

- **Synthetic screens.** `tests/fakedevice.py` is a scripted stand-in for a uiautomator2 device whose
  screens are synthetic hierarchy XML; `goto` and `clip` attributes on a node script what a tap does.
  `tests/deviceflows.py` wires it up as a Home → Following feed with seeded posts.
- **Scrubbed dumps.** `app/igprofiles/<profile>/fixtures/<screen>_<major>.xml`, one set per validated
  version, promoted from a real dump only through `promote-dump`, which replaces the usernames,
  names, places and captions it can identify and prints the leftover text to read before committing.
  [PROFILES.md](PROFILES.md#leak-scan-2026-09-14) records what a leak scan found.
- **Typed helpers.** `tests/support.py` has typed reads of JSON bodies and SQLite rows, database
  seeding, and a fake `urlopen()` response.
- Images, APKs and databases are never committed (`.gitignore`).

## What CI runs

On every non-draft pull request and every push to `main`, `ci.yml` runs tiers 1 to 3: the `Unit tests`
job runs the whole suite with coverage (replay and contract tests included), and the `Lint` job runs
ruff, basedpyright, `lint-imports` and constricter, each through `scripts/check.sh`. Both are skipped when a
change touches only Markdown, `docs/` or workflow files. `coverage.yml` hands on the `Unit tests` job's
figures after each green CI run on a push to `main`, for the badge, and after CI on a same-repository
pull request into `main`, where it comments the pull request's coverage and test count next to `main`'s.
Tier 4 never runs in CI. Everything else CI checks (dependencies, shell,
docs, the image, workflows) is in [CONTRIBUTING.md](CONTRIBUTING.md#what-ci-runs).

## Fuzzing

The one input from outside the project that gets parsed is the hierarchy XML a device returns, and
its parsers in `instadroid.parsing` are pure by contract (above). `tests/fuzz/fuzz_parsing.py` runs
them all (`parse_screen()`) under atheris, seeded with the replay fixtures; anything raised other
than lxml's syntax error on input that isn't XML is a finding.

ClusterFuzzLite runs it continuously (`cflite.yml`, in
[CONTRIBUTING.md](CONTRIBUTING.md#what-ci-runs)): briefly on each pull request that touches what the
parsers run on, and for half an hour weekly, keeping its corpus and any crash as the workflow's artifacts.
`.clusterfuzzlite/` is the build: OSS-Fuzz's Python builder image with a pinned Python 3.14 added
(the image's own is 3.11), the app's lock plus `.clusterfuzzlite/requirements.txt` (atheris and
PyInstaller), and `build.sh`, which packages every `tests/fuzz/fuzz_*.py` with the profile fixtures
as its seed corpus. By hand:

```bash
python tests/fuzz/fuzz_parsing.py -max_total_time=60 local/fuzz-corpus app/igprofiles/v424/fixtures
```

libFuzzer writes the inputs it keeps into the first directory, so the fixtures go second. A new
fuzzer in `tests/fuzz/` is picked up by the ClusterFuzzLite build as is; one that imports a module
reading a data file next to it needs that file added to `build.sh`'s `--add-data` list. Captions
reach the feed through `shared.captions.caption_html()`, which escapes them. See
[OPENSSF-IMPROVEMENTS.md](OPENSSF-IMPROVEMENTS.md).
