# Operations

Running the stack day to day: health, restarts, manual control, alerts, memory, and what's stored
and for how long. Setup is in the [README](../README.md#first-time-setup); the
redroid incidents referred to below are written up in [INCIDENTS.md](INCIDENTS.md).

## Contents

- [Health and restarts](#health-and-restarts)
- [Storage and retention](#storage-and-retention)

## Health and restarts

Every long-running service uses `restart: unless-stopped`, so they come back after a host reboot or a crash;
`docker compose stop` (or `down`) keeps them down. `/status` is a plain-HTML page of recent runs,
with the next run's time, the runs `MAX_RUNS_PER_DAY` still allows in the 24h window, the
allowlist's size and last refresh, and the disk used by media and the database.
`/health` returns 503 — which the compose healthcheck turns into `unhealthy` in `docker ps` — when
no run has finished within `POLL_MAX_HOURS` + 30min of the last one (the loop looks stuck), or no
run has _succeeded_ for 2 × `POLL_MAX_HOURS` + 1h (e.g. a login challenge is waiting for you).
Docker doesn't restart an unhealthy container by itself. After a long downtime the stack reports
unhealthy until its first run finishes. redroid has a healthcheck too, on `sys.boot_completed`, so an
Android that never finishes booting (or crash-looped back into booting) shows as `unhealthy` in
`docker ps`; on a clean start it turns healthy about 20 seconds in. It exists for visibility only,
and nothing acts on it.

**One report of the whole state**: `docker compose exec app python scraper.py doctor` prints the
control state, the last five runs with their result and peak memory, the failure backoff and daily
budget if either is holding runs back, the device over plain adb (boot state, Instagram version and
whether it's running, redroid's memory) and the logcat crash signatures with their fixes. It never
launches Instagram or uiautomator2. [SUPPORT.md](SUPPORT.md) asks for its output with a bug report.

**Manual lock and scrape-now**: before driving the device yourself in scrcpy, lock the scraper so a
scheduled run can't start underneath you, and unlock when done:

```bash
docker compose exec app python scraper.py lock      # or: touch local/data/db/manual.lock
docker compose exec app python scraper.py unlock    # or: rm local/data/db/manual.lock
docker compose exec app python scraper.py scrape-now
```

A run already in progress finishes. The lock holds until you remove it; `LOCK_MAX_HOURS` (default 0) can instead have a lock older than that many hours ignored as forgotten, with a warning. `scrape-now` starts a run within about 30 seconds, but only
once `RUN_NOW_MIN_MINUTES` (default 30) have passed since the last one. The feed server offers the
same as `GET /control`, `POST`/`DELETE /control/lock` and `POST /control/scrape-now` (behind
`FEED_TOKEN` when that's set), and `/status` shows both, with Lock/Unlock and Scrape now buttons
that call those routes.

**The scraper holds itself when Instagram needs a person.** A run that ends on a challenge
("confirm it's you", a code), a login form it couldn't recognise or get past, missing credentials,
or Instagram restricting the account ("Try again later", a locked or suspended account) writes `local/data/db/needs-human.hold` (the error is its text) and no further run
starts, not on the schedule, not from `scrape-now`, not after a restart, until you clear it:

```bash
docker compose exec app python scraper.py unlock    # or: DELETE /control/lock, or rm the file
```

Unlike the manual lock it never expires. Without it the loop would relaunch Instagram, and retype a
wrong password, every poll interval: the kind of repetition that gets an account flagged. `/status`, `/control` and the alert below all show the hold and its reason.
Finish the challenge in scrcpy (or fix the credentials) first, then unlock. A restriction is checked
for at launch, before any dialog is dismissed, and on every feed screen, and the run stops there with
a `restricted` debug dump; leave the account alone for a day or more before unlocking, since runs
that keep meeting a block are what turn it into a ban. Its wording isn't confirmed on a device yet
(`restriction_texts` in `app/igprofiles/v424/selectors.py`).

**Failure alerts**: after each run the scraper raises an alert for a login challenge, for Instagram
restricting the account, for `ALERT_FAILED_RUNS` (default 3) failed runs in a row, optionally for
no new post in `ALERT_NO_POSTS_HOURS`, for an account that seems to have renamed itself (the alert names the
`scraper.py rename` command; it clears once that's run, the suspicion is dismissed with `rename --dismiss`, or the post behind it is pruned),
for a Following-list refresh held back for being far shorter than the stored list (README.md's
"Followed-accounts allowlist"), and for an installed Instagram older than the newest validated build
(it names the build; quiet while `IG_APK_VERSION` is set). Each one is announced once when it's raised and once when it clears, to every URL in `ALERT_URL`
(whitespace-separated): an http(s) URL gets a POST (an [ntfy](https://ntfy.sh) topic URL works as is,
and `user:password@` in it is sent as basic auth), and any other scheme is an
[Apprise](https://github.com/caronc/apprise/wiki) URL, so `discord://`, `tgram://`, `matrix://`,
`gotify://` and `mailto://` work too. With or without that, open
alerts appear as the first entry of `/instagram.xml` and on `/status`, so the feed reader you already
check shows them.

**Heartbeat**: no alert can report a host, Docker or scraper that is down. `HEARTBEAT_URL` is fetched
with a GET after every successful run, so a dead-man's-switch monitor (a
[healthchecks.io](https://healthchecks.io) check, an Uptime Kuma push monitor) notices when the pings stop. Give it a grace period longer than
`POLL_MAX_HOURS` plus a run; a lock, a hold and the failure backoff stop the pings too.

A run that fails for a device reason — adb offline, redroid still booting so the uiautomator server
can't start, Instagram refusing to come to the foreground — is retried after `RETRY_DELAYS_MINUTES`
(default 2, 5, then 15 minutes, with jitter) instead of waiting out a full poll interval. Login
challenges and every other error never retry early. After a device failure, the scraper also saves
a filtered `adb logcat -d` (error and fatal lines plus the known crash-loop signatures from
[INCIDENTS.md](INCIDENTS.md), last `LOGCAT_TAIL_LINES`) to `local/data/debug/logcat_<time>.txt`, so
the log is already on disk before anyone restarts anything.

After consecutive failed runs of any kind, the poll interval doubles per failure (1x, 2x, 4x, ...)
up to `FAILURE_BACKOFF_MAX_HOURS` (default 24), and a success resets it. So broken selectors or a
build that crashes on launch cost one Instagram launch a day, not eight. The count comes from the
runs table, so a restart doesn't reset it; `0` disables the backoff.

On top of that, `MAX_RUNS_PER_DAY` (default 12) caps the runs started in any 24h window, whatever
starts them: the schedule, retries, `scrape-now`, `scraper.py once` or a restart. At the ceiling the
loop waits for the oldest run in the window to age out (and `once` refuses, saying when the next is
allowed). It's the backstop under every other limit; `0` disables it.

Restarting the container doesn't trigger an extra scrape. On startup the scraper looks at the last
recorded run and waits out whatever's left of a poll interval since it finished (or of the first
retry delay, if that run failed for a device reason) before its first scrape. With no recorded run
it starts right away. `SCRAPE_ON_STARTUP=1` restores scraping immediately on every start.

Each run also records the installed Instagram `versionName` and the redroid image (`runs.ig_version`
/ `runs.redroid_image`, both on `/status`), so when the selectors break it's a lookup whether an
Instagram update landed. Each post also stores the version that scraped it (`posts.ig_version`,
first-seen wins on a duplicate merge; `NULL` for posts from before this was added).

**Selector-drift canary**: every run also records its parse yield — cards parsed per screen dump,
the share of cards with a real (non-placeholder) caption, and the share flagged "complete" (see
`parsing.is_weak_caption()`) — as `runs.cards_per_screen`/`share_captioned`/`share_complete`. If any of the
three falls below `SELECTOR_DRIFT_THRESHOLD` (default 0.5, i.e. half) of the rolling average over
the last `SELECTOR_DRIFT_BASELINE_RUNS` successful runs (default 10; needs at least
`SELECTOR_DRIFT_MIN_RUNS`, default 3, prior runs with a nonzero baseline before it judges anything),
a run warning like `selector drift? cards/screen 0.40 vs 3.80 baseline (10 runs)` is raised — this
is meant to catch an Instagram UI change (a moved resource-id, a changed card layout) well before a
run goes fully blank, rather than only noticing once new posts stop arriving. `SELECTOR_DRIFT_BASELINE_RUNS=0` disables it.

Memory: redroid's Android never reclaims memory on its own here, so the scraper manages it. On its
first connect after each start it disables the unused apps in `app/instadroid/tune_packages.txt` (the
same list `scraper.py tune` applies by hand), so they never launch at all. Every
run starts and ends by force-stopping Instagram and a few cached system apps (the end even when the
run fails), and `scraper.py login` stops Instagram when it's done. During a run the scraper reads
redroid's container memory through adb before stories and before each screen, and stops early with
a warning once it reaches `MEMORY_GUARD_PERCENT` (default 85) of the container's limit. Each run
records its peak (`runs.mem_peak_mb`) and any kernel OOM kills inside redroid (`runs.oom_kills`,
also a run warning), shown in `/status`'s "Peak mem" column. A run also stops early, with the same
kind of warning, once it has been going `RUN_MAX_MINUTES` (default 30; a normal run takes 5-15), so a
degraded device can't stretch one run across hours of Instagram use.

The app container's 256m holds the scraper (peak ~125MiB while scraping) and, with `STORY_OCR=1`,
tesseract as its child at the end of a run: 57MiB on a blank full-screen frame and 72MiB on text over
photo-like noise, measured in the image under `--memory 256m` with `scripts/scratch/ocr_memory.py`
(tesseract 5.5.0, one thread, about a second a frame). That leaves roughly 60MiB, so raise the app's
`mem_limit` before adding a second language model. Turning it on also adds tesseract to the image,
240MB to 341MB.

Docker keeps at most 3 × 10MB of log per container (the `x-logging` block
in `docker-compose.yml`), and the healthcheck's own `GET /health` every 30s is left out of the
access log.

## Storage and retention

Every post also gets a `posted_at` column (parsed from its relative/absolute timestamp), which is
what the feed and DB are ordered by — not `scraped_at`, since the newest post is always scraped
_first_ within a run. Before storing a new card, the scraper checks for an existing post by the same
author within a close time window; if either side's caption hasn't rendered yet (empty, or a bare
media description like "Photo 1 of 2 by X, 113 likes"), the two are treated as one post and merged
rather than stored twice.
The first run after upgrading applies this merge once to the existing database. A merge like this
bumps the row's `updated_at` (even though `scraped_at`, when it was first seen, doesn't change) —
the feed's ETag keys off `updated_at`, so a caption correction like this actually reaches FreshRSS
instead of getting cached away as a 304.

Posts (and their media) older than `RETAIN_DAYS` (default 60, `0` keeps everything) are deleted at
the end of every scrape, along with any media file no row references any more, so disk use stays
flat. A carousel's extra slides (beyond the cover, which stays in the same row as before) live in a
small `media` table and are deleted alongside their post. That end-of-run sweep covers
`media/avatars` (one file per account) and `media/stories` too: a crop that was discarded, merged
away or never stored, and an avatar left in an older format, go then. If `MEDIA_MAX_MB` is set, the oldest
posts are removed after that (even if still within `RETAIN_DAYS`) until total size is back under the
cap — worth setting once carousels are captured in full, since a single heavily-posting account can
otherwise grow disk use with no bound but time. Debug dumps in `local/data/debug` are saved as JPEG
and only the newest 12 hierarchy/screenshot pairs (and 12 failure logcats) are kept; any
`.xml`/`.jpg`/`.png`/`.txt` there older
than `DEBUG_RETAIN_DAYS` (default 7) is deleted at the end of every run. Other files in that
directory (e.g. scratch `test*.sqlite` databases) are never touched.

Saved images are WebP by default (`MEDIA_FORMAT=jpeg` switches back). Re-encoding real crops,
WebP came out ~36% smaller than JPEG at the default `MEDIA_QUALITY=95` and ~56% smaller at 90.
Switching formats needs no migration: the database stores each file's name, so earlier files keep
serving, and the orphan sweep and retention handle both extensions.
In the feeds, every image carries its `width`/`height`, each entry gets a `<media:thumbnail>` (the
cover image) for readers that show pictures in list view, and video/Reel titles start with ▶.

**Backups**: at the end of a run, once the newest backup is `BACKUP_EVERY_HOURS` old (default 24), the
scraper writes a consistent copy of the database to `BACKUP_DIR` (default `local/data/db/backups`)
and keeps the newest `BACKUP_KEEP` (default 7); `docker compose exec app python scraper.py backup`
takes one now. The expensive thing to lose is redroid's `/data`, with the logged-in session: stop
redroid and run `scripts/snapshot-android-data.sh [--keep N]` before changing the redroid image or
Instagram build, or a risky recovery step. It writes `local/data/backups/android-<time>.tar.gz`. The app
container sees that folder read-only at `SNAPSHOT_DIR`, so `scraper.py install` can refuse while the
newest snapshot is more than `SNAPSHOT_MAX_DAYS` old.

**The login alone**: `scraper.py login-backup` copies Instagram's app data off the running device,
caches left out, to `BACKUP_DIR/login-<time>.tar.gz` (owner-only), with a `.json` naming the
Instagram build and Android release it came from. `scraper.py login-restore [FILE]` puts the newest
one, or `FILE`, into the installed Instagram, so a fresh `/data` volume (another Android version's
included) or a reset `/data/system` skips the login. Install Instagram first, the backup's build or
newer, since an older build can't open a newer one's databases. The restore moves the app's current data aside to
`/data/local/tmp/instadroid-login-before-<time>` on the device, then hands the files to the new
install's uid and relabels them; `scraper.py login` then shows whether the session held. Both go
over `adb root` with Instagram stopped, and refuse unless `scraper.py lock` holds runs back. Nothing
prunes these files. A restore onto the same install keeps the session
([RUNS.md](RUNS.md#2026-11-20)); onto a fresh `/data` volume, where the keystore and device id are
new, it has not been tried.

Stories live in their own `stories` table and `media/stories` subdirectory, but share `RETAIN_DAYS`
with posts (`MEDIA_MAX_MB`'s size cap only ever considers posts, not stories) — see the README's
"Stories".

**Browsing and search**: `/browse` is a plain-HTML page of every account, each account's timeline
(`?user=`) and a caption search (`?q=`, optionally with `?user=`), paged newest first and behind
`FEED_TOKEN` like the feeds; a browser gets a basic-auth prompt, and the page's links never carry the
token. Every search word must match, each as a prefix of a caption word (`sun` finds `sunset`), case
and accents aside; nothing typed is treated as an operator. The search reads SQLite's FTS5 index
`posts_fts`, which triggers on `posts` keep in step and the first start after upgrading fills. It
holds a copy of the captions plus their index, in the database and so under `MEDIA_MAX_MB`. The feeds'
`?q=` stays a substring match.

**Export**: `docker compose exec app python scraper.py export /db/export` writes every stored post
under that directory, here `local/data/db/export` on the host: `data/<account>/<post>.json`, its
images under `media/`, and static pages from `index.html` (`--format json` leaves the pages out). Run
it again into the same directory, more often than `RETAIN_DAYS` and any `MEDIA_MAX_MB` pruning: it
updates the posts still stored and keeps the rest, so the archive only grows, and each run rebuilds
the pages from everything in it. A post renamed or merged after an export stays under its old account
or id as well. Stories and avatars aren't exported. The directory has to be one the container can
write, and the export never writes outside it, whatever a stored name or a symlink in it says.
