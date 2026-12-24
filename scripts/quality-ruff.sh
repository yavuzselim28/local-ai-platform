#!/usr/bin/env bash
set -eu
if command -v ruff >/dev/null; then exec ruff "$@"; fi
for bin in "$HOME"/Library/Caches/pipx/*/bin/ruff; do
  if [ -x "$bin" ]; then exec "$bin" "$@"; fi
done
echo "Ruff fehlt. Installation: brew install ruff" >&2
exit 1
