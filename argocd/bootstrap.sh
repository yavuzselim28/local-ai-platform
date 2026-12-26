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
MONITORING="$(python3 "$DIR/../scripts/settings.py" monitoring)"
manifest() { sed -e "s|@REPO_URL@|$URL|g" -e "s|@REVISION@|$REVISION|g" -e "s|@WEBUI_SERVICE@|$SERVICE|g" -e "s|@MONITORING@|$MONITORING|g" "$DIR/root.yaml.tmpl"; }
if [ "$PRINT" = 1 ]; then manifest; exit 0; fi
# The network of kind and Docker Desktop comes with 100m CPU and 50Mi: too little here. ArgoCD then cannot look up names any more.
# Only this default is raised: any other limit was set on purpose. If kindnet does not come up again, it gets its old limits back.
DEFAULT='{"cpu":"100m","memory":"50Mi"}'
RAISED='{"cpu":"500m","memory":"200Mi"}'
kindnet() { "${KUBECTL[@]}" --request-timeout=15s -n kube-system "$@"; }
limits() { kindnet get daemonset kindnet -o 'jsonpath={.spec.template.spec.containers[?(@.name=="kindnet-cni")].resources.limits}' 2>/dev/null | tr -d ' ' || true; }
rolled_out() { "${KUBECTL[@]}" -n kube-system rollout status daemonset/kindnet --timeout=60s; }
# In one step and only from the expected values, so nobody else's change is overwritten.
change() {
  local at=/spec/template/spec/containers/0
  kindnet patch daemonset kindnet --type=json -p "[{\"op\":\"test\",\"path\":\"$at/name\",\"value\":\"kindnet-cni\"},\
{\"op\":\"test\",\"path\":\"$at/resources/limits\",\"value\":$1},{\"op\":\"replace\",\"path\":\"$at/resources/limits\",\"value\":$2}]"
}
if [ "$(limits)" = "$DEFAULT" ]; then
  change "$DEFAULT" "$RAISED" || true      # an error does not mean that nothing happened
  if [ "$(limits)" = "$DEFAULT" ]; then
    echo "⚠️  The limits of kindnet could not be raised (500m CPU, 200Mi), it runs as before" >&2
  elif ! rolled_out; then
    { change "$RAISED" "$DEFAULT" && rolled_out; } ||
      { echo "✗ The network (kindnet) does not come up again, ArgoCD was not changed. See: ${KUBECTL[*]} -n kube-system get pods" >&2; exit 1; }
    echo "⚠️  kindnet did not start with higher limits and has its old ones again" >&2
  fi
fi
manifest | "${KUBECTL[@]}" --request-timeout=30s apply -f -
