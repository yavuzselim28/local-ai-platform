#!/usr/bin/env bash
# Points ArgoCD at this checkout's repo (idempotent): root Application → argocd/apps → everything else.
#   argocd/bootstrap.sh             repo = "origin" of this checkout
#   argocd/bootstrap.sh URL         another repo
#   argocd/bootstrap.sh --print     only show the manifest, change nothing
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRINT=0; [ "${1:-}" = "--print" ] && { PRINT=1; shift; }
URL="${1:-$(git -C "$DIR" remote get-url origin)}"
case "$URL" in
  https://*@*) echo "✗ The repo URL contains credentials — use a deploy key or an ArgoCD repo secret instead" >&2; exit 1;;
  https://*|ssh://*|git@*) ;;
  *) echo "✗ Not a repo URL ArgoCD can use: $URL" >&2; exit 1;;
esac
manifest() { sed "s|@REPO_URL@|$URL|g" "$DIR/root.yaml.tmpl"; }
if [ "$PRINT" = 1 ]; then manifest; else manifest | kubectl apply -f -; fi
