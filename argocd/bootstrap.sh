#!/usr/bin/env bash
# Points ArgoCD at this checkout's repo (idempotent): root Application → argocd/apps → everything else.
#   argocd/bootstrap.sh             repo = "origin" of this checkout
#   argocd/bootstrap.sh URL         another repo
#   argocd/bootstrap.sh --revision v1.2.0   follow a tag, commit or another branch (default: main)
#   argocd/bootstrap.sh --print     only show the manifest, change nothing
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRINT=0; URL=""; REVISION=main
while [ $# -gt 0 ]; do
  case "$1" in
    --print) PRINT=1;;
    --revision) REVISION="${2:?--revision needs a tag, commit or branch}"; shift;;
    -*) echo "✗ Unknown option: $1" >&2; exit 2;;
    *) URL="$1";;
  esac
  shift
done
[[ "$REVISION" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || { echo "✗ Not a valid revision: $REVISION" >&2; exit 1; }
URL="${URL:-$(git -C "$DIR" remote get-url origin)}"
case "$URL" in
  https://*@*) echo "✗ The repo URL contains credentials — use a deploy key or an ArgoCD repo secret instead" >&2; exit 1;;
  https://*|ssh://*|git@*) ;;
  http://10.254.254.254[:/]*) ;;   # a repo on this Mac (loopback alias), for trying out a release before publishing it
  *) echo "✗ Not a repo URL ArgoCD can use: $URL" >&2; exit 1;;
esac
KUBECTL=(kubectl)   # always the cluster of this checkout, whatever context is active (scripts/settings.py)
while IFS= read -r arg; do KUBECTL+=("$arg"); done < <(python3 "$DIR/../scripts/settings.py" kubectl)
[ ${#KUBECTL[@]} -gt 1 ] || { echo "✗ No cluster configured (environment.json)" >&2; exit 1; }
SERVICE="$(python3 "$DIR/../scripts/settings.py" webui-service)"
manifest() { sed -e "s|@REPO_URL@|$URL|g" -e "s|@REVISION@|$REVISION|g" -e "s|@WEBUI_SERVICE@|$SERVICE|g" "$DIR/root.yaml.tmpl"; }
if [ "$PRINT" = 1 ]; then manifest; exit 0; fi
# The network of kind and Docker Desktop comes with 100m CPU and 50Mi: too little here. ArgoCD then cannot look up names any more.
# Any other limit was set on purpose and stays.
LIMIT="$("${KUBECTL[@]}" -n kube-system get daemonset kindnet -o 'jsonpath={.spec.template.spec.containers[?(@.name=="kindnet-cni")].resources.limits.memory}' 2>/dev/null || true)"
if [ "$LIMIT" = 50Mi ]; then
  { "${KUBECTL[@]}" -n kube-system set resources daemonset/kindnet -c kindnet-cni --limits=cpu=500m,memory=200Mi &&
    "${KUBECTL[@]}" -n kube-system rollout status daemonset/kindnet --timeout=60s; } ||
    echo "⚠️  kindnet does not run with its new limits (500m CPU, 200Mi). Back: kubectl -n kube-system rollout undo daemonset/kindnet" >&2
fi
manifest | "${KUBECTL[@]}" apply -f -
