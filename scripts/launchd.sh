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

launchd_gone() {   # LABEL — bootout returns before the job is gone; still listed it would pass for the new one
  local _ rc
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    rc=0; launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1 || rc=$?
    [ "$rc" = 113 ] && return 0   # "could not find service"; any other error says nothing about the job
    sleep 1
  done
  return 1
}

launchd_remove() {   # NAME — both the current and the old label; fine if neither is installed
  local prefix
  for prefix in "$LAUNCHD_PREFIX" "$LAUNCHD_OLD_PREFIX"; do
    launchctl bootout "gui/$(id -u)/$prefix.$1" 2>/dev/null || true
    launchd_gone "$prefix.$1" || { echo "✗ $prefix.$1: launchd does not let go of the job" >&2; return 1; }
    rm -f "$LAUNCHD_DIR/$prefix.$1.plist"
  done
}

launchd_load() {   # PLIST LABEL — bootout returns before the old job is gone, bootstrap then fails with error 5: retry
  local _
  for _ in 1 2 3 4 5 6 7 8; do
    launchctl bootstrap "gui/$(id -u)" "$1" 2>/dev/null
    launchctl print "gui/$(id -u)/$2" >/dev/null 2>&1 && return 0   # what counts is the registered job, not the exit code
    sleep 1
  done
  return 1
}

launchd_install() {   # NAME TEMPLATE [HH:MM] — the time replaces the one in the template; keeps the old job if the new one fails
  local dest="$LAUNCHD_DIR/$LAUNCHD_PREFIX.$1.plist" label="$LAUNCHD_PREFIX.$1" tmp old=""
  mkdir -p "$LAUNCHD_DIR" "$HOME/Library/Logs"
  tmp="$(mktemp)"
  launchd_render "$2" "$1" > "$tmp"
  if [ -n "${3:-}" ]; then
    plutil -replace StartCalendarInterval.Hour -integer "$((10#${3%%:*}))" "$tmp"
    plutil -replace StartCalendarInterval.Minute -integer "$((10#${3##*:}))" "$tmp"
  fi
  plutil -lint -s "$tmp" || { rm -f "$tmp"; echo "✗ $1: invalid plist" >&2; return 1; }   # before touching the old one
  if [ -f "$dest" ]; then old="$(mktemp)"; cp "$dest" "$old"; fi
  launchd_remove "$1" || { rm -f "$tmp" "$old"; return 1; }   # nothing replaced, the old job goes on
  mv "$tmp" "$dest"; chmod 644 "$dest"
  if launchd_load "$dest" "$label"; then rm -f "$old"; return 0; fi
  echo "✗ $1: launchd did not load the job" >&2
  if [ -n "$old" ]; then
    mv "$old" "$dest"; chmod 644 "$dest"
    launchd_load "$dest" "$label" && echo "  the previous version is active again" >&2
  fi
  return 1
}
