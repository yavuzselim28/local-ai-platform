#!/usr/bin/env bash
# update-all — update the Homebrew packages and Open WebUI right now (without tests/rollback).
# Normally not needed: the ops agents patch everything every day, with backup and rollback.
# Deliberately not mlx-lm and MemPalace: the patch agent does those with a test (ai test --live) or a rollback.
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
brew update && brew upgrade
"$(dirname "$0")/update-openwebui.sh"
