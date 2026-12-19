#!/usr/bin/env bash
# Downloads the apkeep release app/Dockerfile's ADD pins, checks it against the checksum on that ADD and
# makes it executable at <dest>, so bumping the Dockerfile carries over. new-builds.yml runs it.
#
# Usage: .github/scripts/install_apkeep.sh <dest>
# Run from the repository root.
set -euo pipefail

dest="${1:?usage: $0 <dest>}"
url="$(grep -oE 'https://github\.com/EFForg/apkeep/releases/download/[^ ]+' app/Dockerfile || true)"
sha="$(grep -oE -- '--checksum=sha256:[0-9a-f]{64}' app/Dockerfile | cut -d: -f2 || true)"
if [ -z "$url" ] || [ -z "$sha" ]; then
  echo "$0: couldn't read apkeep's URL and checksum from app/Dockerfile's ADD" >&2
  exit 1
fi
curl -fsSL -o "$dest" "$url"
echo "$sha  $dest" | sha256sum -c -
chmod +x "$dest"
