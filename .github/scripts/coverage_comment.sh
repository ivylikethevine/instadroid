#!/usr/bin/env bash
# Prints coverage.yml's pull request comment: the PR's coverage and tests-passed figures beside main's, read
# from two coverage-badge artifacts (.github/scripts/coverage_badges.sh writes them). The first line is the
# marker coverage.yml finds its earlier comment by. An artifact is data, so only the digits leading a badge's
# message reach the comment; a missing figure prints as "not measured".
#
# Usage: .github/scripts/coverage_comment.sh <pr-dir> <main-dir> <commit> <run-url>
set -euo pipefail

usage="usage: $0 <pr-dir> <main-dir> <commit> <run-url>"
pr="${1:?$usage}"
main="${2:?$usage}"
commit="${3:?$usage}"
run_url="${4:?$usage}"

# fig <dir> <file> - the number leading a badge's message, or nothing
fig() {
  local v=""
  [ -f "$1/$2" ] && v="$(jq -r '.message // ""' "$1/$2" 2>/dev/null || true)"
  v="${v%%[!0-9]*}"
  printf '%s' "$v"
}

# row <label> <unit> <this PR> <main>
row() {
  local now="not measured" was="not measured" change="-"
  [ -z "$3" ] || now="$3$2"
  [ -z "$4" ] || was="$4$2"
  [ -z "$3" ] || [ -z "$4" ] || change="$(printf '%+d' "$(($3 - $4))")"
  printf '| %s | %s | %s | %s |\n' "$1" "$now" "$was" "$change"
}

printf '<!-- coverage-comment -->\n### Coverage\n\n| | This PR | main | Change |\n| --- | ---: | ---: | ---: |\n'
row coverage % "$(fig "$pr" coverage.json)" "$(fig "$main" coverage.json)"
row "tests passed" "" "$(fig "$pr" tests.json)" "$(fig "$main" tests.json)"
printf '\nMeasured at %s by [this CI run](%s). %s\n' "$commit" "$run_url" \
  "The floor is \`fail_under\` in \`pyproject.toml\`; ci.yml enforces it."
