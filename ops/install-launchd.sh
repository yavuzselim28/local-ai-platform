#!/usr/bin/env bash
# Installs (or updates) the ops schedule: daily 9:30 (patch — updates everything).
# Deinstallieren: ./install-launchd.sh --remove
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)/launchd"
# the former Sunday job (com.yavuz.ops-weekly) no longer exists: remove it if still installed
launchctl bootout "gui/$(id -u)/com.yavuz.ops-weekly" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.yavuz.ops-weekly.plist"
for kind in daily; do
  label="com.yavuz.ops-$kind"; dest="$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  if [ "${1:-}" = "--remove" ]; then rm -f "$dest"; echo "entfernt: $label"; continue; fi
  cp "$DIR/$label.plist" "$dest"
  launchctl bootstrap "gui/$(id -u)" "$dest"
  echo "installiert: $label"
done
