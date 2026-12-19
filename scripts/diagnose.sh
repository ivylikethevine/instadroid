#!/usr/bin/env bash
# Triage a slow/failed redroid boot. Codifies the "when redroid boot is slow, adb is stuck offline, or
# automation is flaky, read logcat before restarting" advice (docs/CONTRIBUTING.md, running against a
# real device) as a single command.
#
# Two sources, because the failures this repo has actually hit split across both:
#   - `adb logcat -d`: userspace crashes (system_server, providers, package manager) once logd is
#     up. This is where the appops.xml / idmap / telephony.db / packageinstaller incidents all
#     showed up (see docs/INCIDENTS.md).
#   - host `dmesg`: redroid's Android `/init` runs as the container's PID 1 and, being privileged,
#     writes straight to the host's kernel ring buffer rather than the container's own stdout — so
#     `docker logs ig-redroid` stays almost empty even during a real startup failure (confirmed:
#     erstt/redroid's ENTRYPOINT is literally `/init`, no wrapper that pipes logcat to stdout).
#     Binder-level failures (the 2026-09-10 kernel panic, the Android-15 hwservicemanager crash
#     within ~3s of boot, before adb is even reachable) only ever show up here.
#
# Usage: ./scripts/diagnose.sh [device-serial]   (defaults to the first `adb devices` entry)
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
devices="$(adb devices 2>&1)"
S="${1:-$(awk 'NR==2 {print $1}' <<<"$devices")}"

OUT_DIR="local/data/debug"
mkdir -p "$OUT_DIR"
STAMP="$(date +%Y%m%d%H%M%S)"
LOGCAT_FILE="$OUT_DIR/diagnose-logcat-$STAMP.txt"
DMESG_FILE="$OUT_DIR/diagnose-dmesg-$STAMP.txt"

echo "== host dmesg (last 200 lines, redroid/binder-relevant) =="
if command -v dmesg >/dev/null 2>&1 && dmesg_out="$( (dmesg -T 2>/dev/null || dmesg 2>/dev/null) )"; then
  echo "$dmesg_out" | tail -n 200 | tee "$DMESG_FILE" |
    grep -iE 'binder|redroid|panic|oops|hwservicemanager|servicemanager' || echo "(no matching lines in the tail; full dump saved to $DMESG_FILE)"
else
  echo "can't read the kernel ring buffer (dmesg missing, or this user lacks permission — try" \
    "sudo, or 'sudo sysctl kernel.dmesg_restrict=0'); skipping. This is where an early" \
    "binder/pre-adb crash would show up, so a real startup failure may need it."
fi

echo
echo "== adb device state =="
printf '%s\n' "$devices"

if ! adb -s "$S" shell true >/dev/null 2>&1; then
  echo "adb can't reach $S (still booting, or a binder/servicemanager-level crash before adb comes" \
    "up — see the dmesg output above, this is the case logcat below can't see)."
  exit 1
fi

echo
echo "== adb logcat -d (saved in full to $LOGCAT_FILE) =="
adb -s "$S" logcat -d >"$LOGCAT_FILE" 2>&1

# The signature -> fix table the scraper's failure logcats use too: literal text, a tab, the fix. One pass
# over the log counts each signature and keeps its last 5 lines; awk exits 1 when none matched.
if ! awk -F'\t' '
  NR == FNR {
    if ($1 == "" || $1 ~ /^#/) next
    n++
    pattern[n] = $1
    fix[n] = substr($0, length($1) + 2)
    next
  }
  {
    for (i = 1; i <= n; i++) {
      if (index($0, pattern[i])) {
        seen[i]++
        last[i, seen[i] % 5] = $0
      }
    }
  }
  END {
    for (i = 1; i <= n; i++) {
      if (!seen[i]) continue
      found = 1
      printf "\n-- %dx \"%s\" --\n", seen[i], pattern[i]
      first = seen[i] > 5 ? seen[i] - 4 : 1
      for (j = first; j <= seen[i]; j++) print last[i, j % 5]
      printf "   fix: %s\n", fix[i]
    }
    exit !found
  }
' app/instadroid/crash_signatures.tsv "$LOGCAT_FILE"; then
  echo
  echo "none of the known crash-loop patterns matched; inspect $LOGCAT_FILE directly."
fi
