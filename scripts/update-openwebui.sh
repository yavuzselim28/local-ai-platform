#!/usr/bin/env bash
# update-openwebui — Open WebUI auf die neueste Version bringen, per GitOps:
# Version in charts/open-webui/values.yaml setzen → commit + push → ArgoCD rollt aus → warten, bis sie läuft.
# Ohne DB-Backup und ohne automatischen Rollback — das macht täglich der Patch-Agent (ops patch).
# Zurück auf die alte Version: git revert <commit> && git push  (ArgoCD spielt den alten Stand ein).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "$REPO/scripts/cluster.sh"
VALUES="charts/open-webui/values.yaml"
RAW=$(curl -s https://api.github.com/repos/open-webui/open-webui/releases/latest | python3 -c "import json,sys; print(json.load(sys.stdin)['tag_name'])")
LATEST="${RAW#v}"   # ghcr.io taggt ohne "v" (z.B. 0.11.0), auch wenn der Release-Tag "v0.11.0" heisst
CURRENT=$(sed -n 's|.*open-webui/open-webui:v\{0,1\}\([0-9][0-9A-Za-z.-]*\).*|\1|p' "$REPO/$VALUES" | head -1)
echo "Installiert (laut Git): $CURRENT · neueste Version: $LATEST"
if [ "$CURRENT" = "$LATEST" ]; then echo "Bereits aktuell."; exit 0; fi

# Same checks as the patch agent (ops/lib.py, gitops_push): only from a clean main, and the push is verified
COMMIT=$(cd "$REPO/ops" && python3 -c '
import sys
from agents.patch import set_webui_image
from lib import WEBUI_VALUES, gitops_push
current, latest = sys.argv[1:]
ok, out = gitops_push(WEBUI_VALUES, lambda t: set_webui_image(t, latest), f"chore: Open WebUI {current} → {latest}")
print(out) if ok else sys.exit(f"Nicht aktualisiert: {out}")
' "$CURRENT" "$LATEST")
echo "Gepusht (${COMMIT:0:7}) — ArgoCD rollt aus …"
"${KUBECTL[@]}" annotate application -n argocd open-webui argocd.argoproj.io/refresh=normal --overwrite >/dev/null

for _ in $(seq 1 60); do   # bis zu 10 min
  STATE=$("${KUBECTL[@]}" get application -n argocd open-webui -o jsonpath='{.status.sync.revision} {.status.sync.status} {.status.health.status}')
  VERSION=$(curl -s -m 5 "$WEBUI_URL/api/version" | python3 -c "import json,sys; print(json.load(sys.stdin).get('version',''))" 2>/dev/null || true)
  if [ "$STATE" = "$COMMIT Synced Healthy" ] && [ "$VERSION" = "$LATEST" ]; then
    echo "Fertig: Open WebUI $LATEST läuft (ausgerollt von ArgoCD aus Commit ${COMMIT:0:7})."
    exit 0
  fi
  sleep 10
done
echo "Nach 10 min läuft $LATEST noch nicht (ArgoCD: $STATE, Version: ${VERSION:-?}). Prüfen: https://argocd.local"
echo "Zurück: cd $REPO && git revert --no-edit ${COMMIT:0:7} && git push"
exit 1
