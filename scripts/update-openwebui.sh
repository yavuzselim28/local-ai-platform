#!/usr/bin/env bash
# update-openwebui — bring Open WebUI to the latest version, through GitOps:
# set the version in charts/open-webui/values.yaml → commit + push → ArgoCD rolls it out → wait until it runs.
# Without database backup and automatic rollback — the patch agent does that every day (ai ops patch).
# Back to the old version: git revert <commit> && git push  (ArgoCD brings the old state back).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "$REPO/scripts/cluster.sh"
. "$REPO/scripts/i18n.sh"
VALUES="charts/open-webui/values.yaml"
RAW=$(curl -s https://api.github.com/repos/open-webui/open-webui/releases/latest | python3 -c "import json,sys; print(json.load(sys.stdin)['tag_name'])")
LATEST="${RAW#v}"   # ghcr.io tags without "v" (e.g. 0.11.0), although the release tag is "v0.11.0"
CURRENT=$(sed -n 's|.*open-webui/open-webui:v\{0,1\}\([0-9][0-9A-Za-z.-]*\).*|\1|p' "$REPO/$VALUES" | head -1)
t "Installed (according to git): {current} · latest version: {latest}" current="$CURRENT" latest="$LATEST"
if [ "$CURRENT" = "$LATEST" ]; then t "Already up to date."; exit 0; fi

# Same checks as the patch agent (ops/lib.py, gitops_push): only from a clean main, and the push is verified
COMMIT=$(cd "$REPO/ops" && python3 -c '
import sys
from agents.patch_webui import set_webui_image
from lib import WEBUI_VALUES, gitops_push
from i18n import tr
current, latest = sys.argv[1:]
ok, out = gitops_push(WEBUI_VALUES, lambda t: set_webui_image(t, latest), f"chore: Open WebUI {current} → {latest}")
print(out) if ok else sys.exit(tr("Not updated: {why}", why=out))
' "$CURRENT" "$LATEST")
t "Pushed ({commit}) — ArgoCD rolls it out …" commit="${COMMIT:0:7}"
"${KUBECTL[@]}" annotate application -n argocd open-webui argocd.argoproj.io/refresh=normal --overwrite >/dev/null

for _ in $(seq 1 60); do   # up to 10 min
  STATE=$("${KUBECTL[@]}" get application -n argocd open-webui -o jsonpath='{.status.sync.revision} {.status.sync.status} {.status.health.status}')
  VERSION=$(curl -s -m 5 "$WEBUI_URL/api/version" | python3 -c "import json,sys; print(json.load(sys.stdin).get('version',''))" 2>/dev/null || true)
  if [ "$STATE" = "$COMMIT Synced Healthy" ] && [ "$VERSION" = "$LATEST" ]; then
    t "Done: Open WebUI {latest} is running (rolled out by ArgoCD from commit {commit})." latest="$LATEST" commit="${COMMIT:0:7}"
    exit 0
  fi
  sleep 10
done
t "{latest} is not running after 10 min (ArgoCD: {state}, version: {version}). Check: https://argocd.local" latest="$LATEST" state="$STATE" version="${VERSION:-?}"
t "Back: cd {repo} && git revert --no-edit {commit} && git push" repo="$REPO" commit="${COMMIT:0:7}"
exit 1
