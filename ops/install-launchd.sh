#!/usr/bin/env bash
# Installs (or updates) the ops schedule of this checkout: the daily run that updates everything (dev 9:30 as ops-daily,
# others 10:30 as ops-daily-<name>). The checkout that manages the Mac also installs ops-watch, which reports missed runs.
# Uninstall: ./install-launchd.sh --remove
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/../scripts/launchd.sh"
. "$DIR/../scripts/i18n.sh"
setting() { python3 "$DIR/../scripts/settings.py" "$1"; }
JOB="$(setting daily-job)"; AT="$(setting daily-at)"; HOST="$(setting host)"
if [ "$HOST" = yes ]; then launchd_remove ops-weekly; fi   # the former Sunday job no longer exists
if [ "${1:-}" = "--remove" ]; then
  launchd_remove "$JOB"; t "removed: {job}" job="$JOB"
  if [ "$HOST" = yes ]; then launchd_remove ops-watch; t "removed: {job}" job=ops-watch; fi
  exit 0
fi
launchd_install "$JOB" "$DIR/launchd/ops-daily.plist.tmpl" "$AT"
t "installed: {job} (daily at {at})" job="$LAUNCHD_PREFIX.$JOB" at="$AT"
if [ "$HOST" = yes ]; then
  launchd_install ops-watch "$DIR/launchd/ops-watch.plist.tmpl"
  t "installed: {job} (reports missed runs)" job="$LAUNCHD_PREFIX.ops-watch"
fi
