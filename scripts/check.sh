#!/usr/bin/env bash
# Runs CI's blocking checks locally, the same commands ci.yml's jobs run: each job calls this script
# with its own subcommands, so the two can't drift. Never touches the device or starts a container.
#
#   scripts/check.sh [--all]            every check (the default)
#   scripts/check.sh --fast             python + test: the inner loop for a Python change
#   scripts/check.sh --lint             every static check: python, shell, docs, workflows, docker
#   scripts/check.sh <subcommand>...    only those; `test -- <pytest args>` passes arguments on to pytest
#   scripts/check.sh --install [...]    first install the CI tools at the mise lock's versions
#
# Subcommands, and the ci.yml job that runs each:
#   python     ruff (check + format), basedpyright, lint-imports, constricter         (Lint)
#   test       pytest with coverage; the floor is pyproject.toml's fail_under          (Unit tests)
#   audit      pip-audit over both hashed locks (needs the network)                    (audit)
#   osv        osv-scanner over every lockfile (needs the network)                     (scorecard.yml)
#   shell      shellcheck, shfmt                                                        (Quick lint)
#   docs       markdownlint, prettier, lychee --offline, typos, docs-drift, plan-scan   (Quick lint)
#   workflows  actionlint, lint-workflows, zizmor                                      (Quick lint)
#   docker     hadolint (advisory), compose (`docker compose config` + bundle)         (docker)
# Each name on the right of a group is a subcommand too. The image build, smoke test and Trivy scan
# stay CI-only, as do gitleaks and dependency review. No ci.yml job runs osv: Scorecard's
# Vulnerabilities check scans the same lockfiles after a merge, and this runs it before one.
#
# Tools come from the dev venv (local/.venv, activated or not; CONTRIBUTING's development setup),
# .github/node_modules (`npm ci`, run here when the lock is newer), mise and PATH. With mise
# installed, the bin directories of the tools it manages here, the CI tools at
# .config/mise/mise.lock's versions among them, go first on PATH; --install runs `mise install`.
# Locally a missing tool is reported as SKIP; under CI (CI=true) it fails the run, and setup-tools
# has put the lock's tools on PATH. PIP_AUDIT_ARGS adds arguments to pip-audit, split on
# whitespace (advisories.yml's Markdown report flags).
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root" || exit 2

all_groups=(python test audit osv shell docs workflows docker)

usage() {
  sed -n '2,/^set -uo/{/^set -uo/d;s/^# \{0,1\}//;p}' "$0"
  exit "${1:-0}"
}

# Colour for a terminal; a check run in parallel writes to a file, and inherits the decision.
if [ -n "${CHECK_COLOR:-}" ] || { [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; }; then
  export CHECK_COLOR=1
  bold=$'\e[1m' red=$'\e[31m' green=$'\e[32m' yellow=$'\e[33m' reset=$'\e[0m'
else
  bold="" red="" green="" yellow="" reset=""
fi

# --- arguments -----------------------------------------------------------------------------------

install=""
selected=()
pytest_args=()
one="" # --one <dir> <index> <check>: run one check for a parallel run (see the dispatch below)
while [ $# -gt 0 ]; do
  case "$1" in
  -h | --help) usage ;;
  --one)
    one="$4"
    exec >"$2/$3.out" 2>&1
    export CHECK_RESULTS="$2/$3.results"
    [ ! -s "$2/pytest-args" ] || mapfile -d '' pytest_args <"$2/pytest-args"
    shift 4
    break
    ;;
  --install) install=1 ;;
  --all) selected+=("${all_groups[@]}") ;;
  --fast) selected+=(python test) ;;
  --lint) selected+=(python shell docs workflows docker) ;;
  --)
    shift
    pytest_args=("$@")
    break
    ;;
  -*)
    echo "check.sh: unknown option $1" >&2
    usage 2 >&2
    ;;
  *) selected+=("$1") ;;
  esac
  shift
done

# --- tools ---------------------------------------------------------------------------------------

has_mise=""
[ "${CI:-}" != true ] && command -v mise >/dev/null 2>&1 && has_mise=1

if [ -n "$install" ]; then
  if ! command -v mise >/dev/null 2>&1; then
    echo "check.sh: --install needs mise, which installs the CI tools .config/mise/mise.lock pins" >&2
    exit 1
  fi
  mise install || exit 1
  [ "${#selected[@]}" -gt 0 ] || exit 0
fi
[ "${#selected[@]}" -gt 0 ] || selected=("${all_groups[@]}")

if [ -n "$has_mise" ]; then
  mise_bins="$(mise bin-paths 2>/dev/null | paste -sd: -)" || mise_bins=""
  [ -z "$mise_bins" ] || PATH="$mise_bins:$PATH"
fi
if [ -z "${VIRTUAL_ENV:-}" ] && [ -x local/.venv/bin/python ]; then
  PATH="$root/local/.venv/bin:$PATH"
fi
export PATH

# --- bookkeeping ---------------------------------------------------------------------------------

results=()
failed=0

record() {                             # <status> <name> [detail]
  if [ -n "${CHECK_RESULTS:-}" ]; then # a parallel run's check: its results go back through a file
    printf '%s\t%s\t%s\n' "$1" "$2" "${3:-}" >>"$CHECK_RESULTS"
    return
  fi
  local color="$green"
  case "$1" in
  FAIL) color="$red" failed=1 ;;
  SKIP | WARN) color="$yellow" ;;
  esac
  results+=("$(printf '%s%-5s%s %s%s' "$color" "$1" "$reset" "$2" "${3:+ ($3)}")")
}

# missing <name> <detail> [local hint] - a check that can't run: FAIL under CI, SKIP locally (with the hint)
missing() {
  if [ "${CI:-}" = true ]; then
    record FAIL "$1" "$2"
  else
    record SKIP "$1" "$2${3:-}"
  fi
}

# need <name> <tool>... - true when every tool is on PATH, each with a pin_note; otherwise `missing`
need() {
  local name="$1" tool
  shift
  for tool in "$@"; do
    if command -v "$tool" >/dev/null 2>&1; then
      pin_note "$tool"
      continue
    fi
    missing "$name" "$tool not installed" "${install:-; CI tools: scripts/check.sh --install}"
    return 1
  done
}

# a CI tool on PATH that isn't the binary mise gives for the lock gets a note, not a failure; a tool mise
# doesn't manage here, or one from the dev venv (its python, say), gets nothing
pin_note() {
  local have want
  [ -n "$has_mise" ] || return 0
  have="$(command -v "$1")" || return 0
  case "$have" in "$root/local/.venv/"* | "${VIRTUAL_ENV:-/nonexistent}/"*) return 0 ;; esac
  want="$(mise which "$1" 2>/dev/null)" || return 0
  [ "$have" = "$want" ] ||
    echo "${yellow}note:${reset} $have isn't the lock's $want; scripts/check.sh --install installs it"
}

# run <name> <command>... - run one check and record it
run() {
  local name="$1"
  shift
  printf '\n%s==> %s%s\n' "$bold" "$name" "$reset"
  if "$@"; then
    record OK "$name"
  else
    record FAIL "$name"
  fi
}

# advisory <name> <command>... - like run, but findings are a WARN, and under GitHub Actions the output
# goes to $RUNNER_TEMP/check-<name>.txt with `<name>-findings=true` in $GITHUB_OUTPUT for an
# advisory-note step to pick up
advisory() {
  local name="$1" report rc=0
  shift
  printf '\n%s==> %s (advisory)%s\n' "$bold" "$name" "$reset"
  report="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/check-$name.txt"
  "$@" 2>&1 | tee "$report" || rc=$?
  if [ "$rc" -eq 0 ]; then
    record OK "$name"
  else
    record WARN "$name" "advisory, exit $rc"
    [ -z "${GITHUB_OUTPUT:-}" ] || echo "$name-findings=true" >>"$GITHUB_OUTPUT"
  fi
}

# repo_files <pathspec>... - NUL-separated tracked and untracked-but-not-ignored files that exist: what
# a CI checkout of this tree would hold once committed
repo_files() {
  git ls-files -z --cached --others --exclude-standard -- "$@" |
    while IFS= read -r -d '' f; do [ -f "$f" ] && printf '%s\0' "$f"; done
}

# md_files - fill $markdown with the Markdown files, listed once however many docs checks ask
markdown=()
md_files() { [ "${#markdown[@]}" -gt 0 ] || mapfile -d '' markdown < <(repo_files '*.md'); }

node_tools() {
  local bin=.github/node_modules/.bin
  if [ ! -x "$bin/markdownlint-cli2" ] || [ ! -x "$bin/prettier" ] ||
    [ .github/package-lock.json -nt .github/node_modules/.package-lock.json ]; then
    need "npm ci" npm || return 1
    echo "npm ci in .github (markdownlint-cli2 + prettier, from package-lock.json)"
    npm ci --prefix .github --ignore-scripts --no-audit --no-fund >/dev/null || {
      record FAIL "npm ci"
      return 1
    }
  fi
}

# --- checks --------------------------------------------------------------------------------------

check_ruff() {
  need ruff ruff || return
  run "ruff check" ruff check .
  run "ruff format" ruff format --check .
}

# basedpyright leaves out everything under a dot-directory, named on the command line or not, so the Python
# CI helpers are a project of their own: .github/scripts/pyrightconfig.json extends pyproject.toml's settings
# from inside the folder.
check_basedpyright() {
  need basedpyright basedpyright || return
  run basedpyright basedpyright
  run "basedpyright (.github/scripts)" basedpyright --project .github/scripts
}

check_lint_imports() {
  need lint-imports lint-imports || return
  run lint-imports lint-imports
}

# Every variable annotated where it's first bound, at pyproject.toml's [tool.constricter] level
check_constricter() {
  need constricter constricter || return
  run constricter constricter app tests .github/scripts
}

check_test() {
  need test python || return
  mkdir -p local # pyproject.toml keeps coverage's data file there
  # pytest-cov enforces, and reports, pyproject.toml's fail_under
  run "pytest + coverage" python -m pytest -q --cov --cov-report=term "${pytest_args[@]}"
}

check_audit() {
  need pip-audit pip-audit || return
  local -a extra=()
  read -ra extra <<<"${PIP_AUDIT_ARGS:-}" # whitespace-split, unglobbed
  # Both locks are fully pinned and hashed, so pip-audit checks exactly those versions without resolving.
  run pip-audit pip-audit --disable-pip --require-hashes -r app/requirements.txt -r requirements-dev.txt \
    --strict "${extra[@]}"
}

# Every lockfile git doesn't ignore, as Scorecard's Vulnerabilities check reads them; an osv-scanner.toml
# beside a lockfile (.github's) accepts the advisories it lists for that lockfile alone.
check_osv() {
  need osv-scanner osv-scanner || return
  run osv-scanner osv-scanner scan source --recursive .
}

check_shellcheck() {
  need shellcheck shellcheck || return
  local -a files
  mapfile -d '' files < <(repo_files '*.sh')
  run shellcheck shellcheck -S warning "${files[@]}"
}

check_shfmt() {
  need shfmt shfmt || return
  local -a files
  mapfile -d '' files < <(repo_files '*.sh')
  # style from .editorconfig
  run shfmt shfmt -d "${files[@]}"
}

check_markdownlint() {
  node_tools || return
  md_files
  run markdownlint .github/node_modules/.bin/markdownlint-cli2 "${markdown[@]}"
}

check_prettier() {
  node_tools || return
  md_files
  run prettier .github/node_modules/.bin/prettier --check "${markdown[@]}"
}

check_lychee() {
  need lychee lychee || return
  md_files
  # relative links and #fragments only; link-check.yml checks external links after merge. Settings both
  # share (accepted codes, excluded paths, retries) are lychee.toml's.
  run "lychee (offline)" lychee --config lychee.toml --offline --include-fragments --no-progress "${markdown[@]}"
}

check_typos() {
  need typos typos || return
  run typos typos
}

check_docs_drift() {
  need docs-drift python || return
  run docs-drift python .github/scripts/docs_drift.py
}

# The committed plans (docs/plans/) and agent rules (.claude/rules/), for a developer's paths, addresses
# and names: both are public once merged. Locally the scan reads the developer's own lists. A hosted
# runner has none, and the login the scan blocks there is a word a plan about CI spells, so an allow
# file excuses it. With no gitleaks binary on PATH the scan leaves secrets to ci.yml's gitleaks step.
check_plan_scan() {
  need plan-scan rg jq || return
  local data
  if [ "${CI:-}" = true ]; then
    data="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/plan-scan"
    mkdir -p "$data"
    printf 'runner\n' >"$data/allow"
    run plan-scan env PLAN_SCAN_DIR="$data" .claude/plan-scan
  else
    run plan-scan .claude/plan-scan
  fi
}

check_actionlint() {
  need actionlint actionlint shellcheck || return
  run actionlint actionlint
}

check_lint_workflows() {
  need lint-workflows yq jq || return
  run lint-workflows .github/scripts/lint_workflows.sh
}

check_zizmor() {
  need zizmor zizmor || return
  local -a offline=()
  # with no token zizmor can't reach the API for its online audits, so say so rather than half-try
  [ -n "${GH_TOKEN:-}" ] || offline=(--offline)
  # workflows, composite actions and dependabot.yml (which has audits of its own) by name, not all of
  # .github/: zizmor would also collect the workflows inside .github/node_modules
  run zizmor zizmor --min-severity=medium "${offline[@]}" .github/workflows .github/actions .github/dependabot.yml
}

check_hadolint() {
  need hadolint hadolint || return
  advisory hadolint hadolint --failure-threshold warning app/Dockerfile
}

check_compose() {
  if ! docker compose version >/dev/null 2>&1; then
    missing "docker compose config" "docker compose not available"
    return
  fi
  # config only reads files; nothing starts. Interpolation uses .env.example, like CI;
  # --no-env-resolution: env_file's .env needn't exist.
  # shellcheck disable=SC2329 # called through run
  compose_config() {
    docker compose --env-file .env.example config -q --no-env-resolution &&
      docker compose --env-file .env.example --profile freshrss config -q --no-env-resolution
  }
  run "docker compose config" compose_config
  # The deploy bundle a release attaches (.github/scripts/release_bundle.sh), with a placeholder digest.
  # shellcheck disable=SC2329 # called through run
  bundle_config() {
    local work archive status=0
    work="$(mktemp -d "${TMPDIR:-/tmp}/bundle-check.XXXXXX")"
    archive="$(.github/scripts/release_bundle.sh "ghcr.io/example/instadroid@sha256:$(printf '%064d' 0)" \
      check "$work")" &&
      tar -xzf "$archive" -C "$work" &&
      docker compose --project-directory "$work/instadroid-check" \
        --env-file "$work/instadroid-check/.env.example" config -q --no-env-resolution || status=$?
    case "$work" in */bundle-check.??????) rm -r -- "$work" ;; esac
    return "$status"
  }
  run "release bundle config" bundle_config
}

# --- dispatch ------------------------------------------------------------------------------------

if [ -n "$one" ]; then # a parallel run's check (below), in a process of its own
  "check_$one"
  exit 0
fi

# Each group's checks, by their check_<name> functions. Every check records its own result, so a group
# runs all of its checks whatever the others did.
checks=()
for sub in "${selected[@]}"; do
  case "$sub" in
  python) checks+=(ruff basedpyright lint_imports constricter) ;;
  shell) checks+=(shellcheck shfmt) ;;
  docs) checks+=(markdownlint prettier lychee typos docs_drift plan_scan) ;;
  workflows) checks+=(actionlint lint_workflows zizmor) ;;
  docker) checks+=(hadolint compose) ;;
  # test, audit, osv, or a single check by name, hyphens as underscores
  *)
    if declare -F "check_${sub//-/_}" >/dev/null; then
      checks+=("${sub//-/_}")
    else
      echo "check.sh: unknown subcommand $sub" >&2
      usage 2 >&2
    fi
    ;;
  esac
done

if [ "${#checks[@]}" -eq 1 ]; then
  "check_${checks[0]}"
else
  # The checks run side by side, up to one a CPU, each as `check.sh --one` writing its output and results
  # to files here, and each one's output is shown in turn once all are done. xargs, not background jobs:
  # those ignore Ctrl-C in a script, and xargs's children don't, so an interrupted run leaves none behind.
  case " ${checks[*]} " in *" markdownlint "* | *" prettier "*) node_tools ;; esac # npm ci once, before both
  work="$(mktemp -d "${TMPDIR:-/tmp}/check.XXXXXX")"
  # shellcheck disable=SC2064 # $work is fixed by now
  trap "case '$work' in */check.??????) rm -r -- '$work' ;; esac" EXIT
  [ "${#pytest_args[@]}" -eq 0 ] || printf '%s\0' "${pytest_args[@]}" >"$work/pytest-args"
  for i in "${!checks[@]}"; do printf '%s %s\n' "$i" "${checks[$i]}"; done |
    xargs -P "$(nproc 2>/dev/null || echo 4)" -n 2 bash "$0" --one "$work"
  for i in "${!checks[@]}"; do
    cat "$work/$i.out"
    [ ! -f "$work/$i.results" ] || while IFS=$'\t' read -r status name detail; do
      record "$status" "$name" "$detail"
    done <"$work/$i.results"
  done
fi

printf '\n%sSummary%s\n' "$bold" "$reset"
printf '  %s\n' "${results[@]}"
exit "$failed"
