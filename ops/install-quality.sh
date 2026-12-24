#!/usr/bin/env bash
# Install only on the developer Mac. No RunAtLoad, no review during installation.
set -euo pipefail
dir="$(cd "$(dirname "$0")" && pwd)"
. "$dir/../scripts/launchd.sh"
if [ "${1:-}" = --remove ]; then
  launchd_remove quality-weekly
  exit 0
fi
[ "$(python3 "$dir/../scripts/settings.py" host)" = yes ] || exit 1
launchd_install quality-weekly "$dir/launchd/quality-weekly.plist.tmpl"
