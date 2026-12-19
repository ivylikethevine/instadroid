#!/usr/bin/env bash
# publish.yml's gate, the only check before a release is built and promoted. With a tag: the tag is
# vX.Y.Z or vX.Y.Z-<prerelease>, a signed annotated tag on <sha> by a key in .github/allowed_signers, and
# <sha> is on main. With or without one (a dispatch rehearsal has none): a full ci.yml run passed on <sha>,
# waiting up to 20 minutes for one still running. Prints `prerelease=true|false` for a tag, for
# $GITHUB_OUTPUT; every failure is an ::error:: line and exit 1.
#
# Usage: .github/scripts/release_gate.sh <owner/repo> <sha> [<tag>]
# Run from a checkout holding .github/allowed_signers (the tagged commit's), with GH_TOKEN able to read
# the repository's Actions runs. A tag is fetched from origin, so it can be checked before it is pushed
# only from a clone whose origin already has it.
set -euo pipefail

usage="usage: $0 <owner/repo> <sha> [<tag>]"
repo="${1:?$usage}"
sha="${2:?$usage}"
tag="${3:-}"

fail() {
  echo "::error::$1" >&2
  exit 1
}

if [ -n "$tag" ]; then
  # A hyphen makes a prerelease (v1.0.0-rc1); build metadata (`+...`) isn't accepted in a tag.
  [[ "$tag" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z.-]+)?$ ]] ||
    fail "$tag isn't vX.Y.Z or vX.Y.Z-<prerelease>"

  # checkout recreates the tag as a lightweight ref to the commit, which drops the signed tag object, so
  # fetch the real one (a public repository: no credentials needed)
  git fetch --no-tags --depth=1 origin "+refs/tags/$tag:refs/tags/$tag" >&2
  [ "$(git cat-file -t "refs/tags/$tag")" = tag ] ||
    fail "$tag is a lightweight tag; release tags are signed annotated tags (git tag -s)"
  [ "$(git rev-parse "refs/tags/$tag^{commit}")" = "$sha" ] ||
    fail "$tag no longer points at $sha; it moved after this run started"
  git -c gpg.format=ssh -c gpg.ssh.allowedSignersFile=.github/allowed_signers tag -v "$tag" >&2 ||
    fail "$tag isn't signed by a key in .github/allowed_signers"

  # "identical": main's tip; "ahead": main has moved past it. Anything else isn't on main.
  status="$(gh api "repos/$repo/compare/$sha...main" --jq .status)"
  case "$status" in
  identical | ahead) echo "$sha is on main" >&2 ;;
  *) fail "$sha isn't on main (compare status: $status); tag a commit from main" ;;
  esac
fi

# Only runs that ran every job count: a push to main, the weekly schedule, or a dispatch. A draft pull
# request's run skips every job and still concludes success. A tag pushed right after a merge waits for
# that push's run, up to 20 minutes. To rehearse a commit that only has pull request runs, dispatch ci.yml
# on its branch first.
runs="repos/$repo/actions/workflows/ci.yml/runs?head_sha=$sha&per_page=100"
full='.workflow_runs[] | select(.event == "push" or .event == "schedule" or .event == "workflow_dispatch")'
# one listing per round: "<green> <pending>", counted over the full runs
counts="[$full] | [map(select(.conclusion == \"success\")), map(select(.status != \"completed\"))] | map(length) | @tsv"
passed=false
for _ in $(seq 1 40); do
  read -r green pending <<<"$(gh api "$runs" --jq "$counts")"
  if [ "$green" -gt 0 ]; then
    passed=true
    break
  fi
  [ "$pending" -gt 0 ] || break
  echo "ci.yml is still running on $sha; waiting" >&2
  sleep 30
done
[ "$passed" = true ] || fail "no successful full ci.yml run on $sha; re-run this workflow once CI is green"
echo "ci.yml passed on $sha" >&2

if [ -n "$tag" ]; then
  case "$tag" in
  *-*) echo "prerelease=true" ;;
  *) echo "prerelease=false" ;;
  esac
fi
