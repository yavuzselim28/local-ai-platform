#!/usr/bin/env bash
# update-all — Homebrew-Pakete und Open WebUI sofort aktualisieren (ohne Tests/Rollback).
# Normalerweise nicht nötig: Die Ops-Agenten patchen täglich (Brew) und sonntags (Rest) mit Backup und Rollback.
# mlx-lm und MemPalace bewusst nicht: die macht der Patch-Agent mit Test (ai-test --live) bzw. Rollback.
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
brew update && brew upgrade
"$(dirname "$0")/update-openwebui.sh"
