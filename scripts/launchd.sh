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

launchd_restore() {   # DIR NAME — the plists saved in DIR are in place and loaded again, nothing else of this job is
  local prefix rc=0
  for prefix in "$LAUNCHD_PREFIX" "$LAUNCHD_OLD_PREFIX"; do      # the new job can be registered although nobody confirmed it
    launchctl bootout "gui/$(id -u)/$prefix.$2" 2>/dev/null || true
    launchd_gone "$prefix.$2" || rc=1
  done
  for prefix in "$LAUNCHD_PREFIX" "$LAUNCHD_OLD_PREFIX"; do
    if [ -f "$1/$prefix" ]; then
      { cp "$1/$prefix" "$LAUNCHD_DIR/$prefix.$2.plist" && chmod 644 "$LAUNCHD_DIR/$prefix.$2.plist"; } || { rc=1; continue; }
      launchd_load "$LAUNCHD_DIR/$prefix.$2.plist" "$prefix.$2" || rc=1
    else
      rm -f "$LAUNCHD_DIR/$prefix.$2.plist" || rc=1
    fi
  done
  return $rc
}

launchd_install() {   # NAME TEMPLATE [HH:MM] — the time replaces the one in the template; keeps the old job if the new one fails
  local dest="$LAUNCHD_DIR/$LAUNCHD_PREFIX.$1.plist" label="$LAUNCHD_PREFIX.$1" tmp prefix
  mkdir -p "$LAUNCHD_DIR" "$HOME/Library/Logs"
  tmp="$(mktemp -d)" || return 1
  launchd_render "$2" "$1" > "$tmp/new"
  if [ -n "${3:-}" ]; then
    plutil -replace StartCalendarInterval.Hour -integer "$((10#${3%%:*}))" "$tmp/new"
    plutil -replace StartCalendarInterval.Minute -integer "$((10#${3##*:}))" "$tmp/new"
  fi
  plutil -lint -s "$tmp/new" || { rm -rf "$tmp"; echo "✗ $1: invalid plist" >&2; return 1; }   # before touching the old one
  for prefix in "$LAUNCHD_PREFIX" "$LAUNCHD_OLD_PREFIX"; do      # the job can still be there under its old label
    [ ! -f "$LAUNCHD_DIR/$prefix.$1.plist" ] || cp "$LAUNCHD_DIR/$prefix.$1.plist" "$tmp/$prefix" ||
      { rm -rf "$tmp"; echo "✗ $1: cannot save the old plist" >&2; return 1; }
  done
  if launchd_remove "$1" && cp "$tmp/new" "$dest" && chmod 644 "$dest" && launchd_load "$dest" "$label"; then
    rm -rf "$tmp"; return 0
  fi
  echo "✗ $1: launchd did not load the job" >&2
  if [ -f "$tmp/$LAUNCHD_PREFIX" ] || [ -f "$tmp/$LAUNCHD_OLD_PREFIX" ]; then
    if launchd_restore "$tmp" "$1"; then echo "  the previous version is active again" >&2
    else echo "  the previous version is NOT active, its plist is still in $tmp" >&2; return 1; fi
  elif ! launchd_restore "$tmp" "$1"; then      # nothing to bring back, but the new job can be registered without confirmation
    echo "  the new job may still be registered: launchctl bootout gui/$(id -u)/$label" >&2
  fi
  rm -rf "$tmp"
  return 1
}
