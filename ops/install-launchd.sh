#!/usr/bin/env bash
# Installs (or updates) the ops schedule: daily 9:30 (patch — updates everything).
# Deinstallieren: ./install-launchd.sh --remove
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/../scripts/launchd.sh"
launchd_remove ops-weekly   # the former Sunday job no longer exists
if [ "${1:-}" = "--remove" ]; then launchd_remove ops-daily; echo "entfernt: ops-daily"; exit 0; fi
launchd_install ops-daily "$DIR/launchd/ops-daily.plist.tmpl"
echo "installiert: $LAUNCHD_PREFIX.ops-daily"
