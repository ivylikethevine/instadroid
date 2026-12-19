#!/usr/bin/env bash
# Prints a release's page: what changed (<dir>/changed.md, release_notes.sh's list; else <dir>/generated.md,
# GitHub's generated list; else a line saying neither could be made), a vulnerability note when the scan
# found any, the image table, and how to pull, run and verify the image. A missing list never stops it:
# the release ships with what there is.
#
# Usage: .github/scripts/release_page.sh <dir>
# Reads from the environment: IMAGE, DIGEST, TAGS (one image:tag a line), REPO, TAG, PREV (the previous
# non-prerelease tag, or empty) and FOUND (the scan's finding count). publish.yml's release job runs it;
# to preview a page, set those and point <dir> at a folder holding either list.
set -euo pipefail

dir="${1:?usage: $0 <dir>}"
# An unset value prints empty rather than failing: nothing here may stop a release.
IMAGE="${IMAGE-}" DIGEST="${DIGEST-}" TAGS="${TAGS-}" REPO="${REPO-}" TAG="${TAG-}" PREV="${PREV-}" FOUND="${FOUND-}"

if [ -s "$dir/changed.md" ]; then
  cat "$dir/changed.md"
  [ -z "$PREV" ] || printf '\n**Full Changelog**: https://github.com/%s/compare/%s...%s\n' "$REPO" "$PREV" "$TAG"
elif [ -s "$dir/generated.md" ]; then
  printf 'The merged pull requests:\n\n'
  cat "$dir/generated.md"
else
  echo "The list of what changed couldn't be generated for this release."
fi
if [ "$FOUND" != 0 ]; then
  printf '\n## Known vulnerabilities\n\nThe scan found fixable HIGH or CRITICAL vulnerabilities in this image: see the [Security tab](https://github.com/%s/security/code-scanning?query=tool%%3ATrivy), category release-image.\n' "$REPO"
fi
printf '\n## Images\n\n| Image | Tag | Digest |\n|---|---|---|\n'
while IFS= read -r tag; do
  [ -n "$tag" ] || continue
  echo "| \`$IMAGE\` | \`${tag#*:}\` | \`$DIGEST\` |"
done <<<"$TAGS"
first_tag="$(head -n1 <<<"$TAGS")"
cat <<EOF

### Pull

\`\`\`bash
docker pull $IMAGE@$DIGEST
# or by tag: docker pull $first_tag
\`\`\`

### Run it without a clone

\`instadroid-$TAG.tar.gz\` below holds \`docker-compose.yml\` with this image pinned by
digest, \`.env.example\` and the host scripts. No checkout or image build needed:

\`\`\`bash
tar -xzf instadroid-$TAG.tar.gz && cd instadroid-$TAG
cp .env.example .env    # fill in IG_USERNAME / IG_PASSWORD
scripts/preflight.sh    # checks the host before redroid's first start
docker compose pull && docker compose up -d
\`\`\`

### Verify provenance

\`\`\`bash
gh attestation verify oci://$IMAGE@$DIGEST --repo $REPO
\`\`\`

### Verify the SBOM

\`\`\`bash
gh attestation verify oci://$IMAGE@$DIGEST --repo $REPO \\
  --predicate-type https://spdx.dev/Document/v2.3
\`\`\`
EOF
