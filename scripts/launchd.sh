# Sourced by memory/install.sh and ops/install-launchd.sh: LaunchAgents from templates (@HOME@, @REPO@, @NAME@).
# Labels: local-ai-platform.<name>. Until 12/2026 they were com.yavuz.<name>; an agent
# with the old label is removed, otherwise two would run side by side.
LAUNCHD_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAUNCHD_PREFIX="local-ai-platform"
LAUNCHD_OLD_PREFIX="com.yavuz"
LAUNCHD_DIR="$HOME/Library/LaunchAgents"

launchd_render() {   # TEMPLATE [NAME] → plist on stdout; NAME defaults to the template's
  local name="${2:-$(basename "$1" .plist.tmpl)}"
  sed -e "s|@NAME@|$name|g" -e "s|@REPO@|$LAUNCHD_REPO|g" -e "s|@HOME@|$HOME|g" "$1"
}

launchd_remove() {   # NAME — both the current and the old label; fine if neither is installed
  local prefix
  for prefix in "$LAUNCHD_PREFIX" "$LAUNCHD_OLD_PREFIX"; do
    launchctl bootout "gui/$(id -u)/$prefix.$1" 2>/dev/null || true
    rm -f "$LAUNCHD_DIR/$prefix.$1.plist"
  done
}

launchd_install() {   # NAME TEMPLATE [HH:MM] — the time replaces the one in the template
  local dest="$LAUNCHD_DIR/$LAUNCHD_PREFIX.$1.plist" tmp
  mkdir -p "$LAUNCHD_DIR" "$HOME/Library/Logs"
  tmp="$(mktemp)"
  launchd_render "$2" "$1" > "$tmp"
  if [ -n "${3:-}" ]; then
    plutil -replace StartCalendarInterval.Hour -integer "$((10#${3%%:*}))" "$tmp"
    plutil -replace StartCalendarInterval.Minute -integer "$((10#${3##*:}))" "$tmp"
  fi
  plutil -lint -s "$tmp" || { rm -f "$tmp"; echo "✗ $1: invalid plist" >&2; return 1; }   # before touching the old one
  launchd_remove "$1"
  mv "$tmp" "$dest"; chmod 644 "$dest"
  launchctl bootstrap "gui/$(id -u)" "$dest"
}
