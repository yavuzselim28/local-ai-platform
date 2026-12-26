#!/usr/bin/env bash
# The key Prometheus reads /metrics of the AI gateway with (docs/monitoring.md): on this Mac and, encrypted, in git.
#   scripts/metrics-key.sh              make a new one; the old one stays valid as well
#   scripts/metrics-key.sh --drop-old   remove the old one, once the cluster of this checkout has the new one
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SECRET=secrets/metrics-key.enc.yaml
FILE="$HOME/Library/Application Support/ai-gateway/metrics-key"
stop() { echo "✗ $1" >&2; exit 1; }
keys() { if [ -e "$FILE" ]; then grep -c . "$FILE" || true; else echo 0; fi; }
case "${1:-}" in
  "")
    [ "$(keys)" -le 1 ] || stop "The last change is not finished: scripts/metrics-key.sh --drop-old"
    mkdir -p "$(dirname "$FILE")"
    trap 'rm -f "$FILE.new" "$FILE.enc"' EXIT
    openssl rand -hex 32 > "$FILE.new"
    grep -Eqx '[0-9a-f]{64}' "$FILE.new" || stop "No key was made"
    { sed '/^stringData:/,$d' "$SECRET" 2>/dev/null | grep '^#' || true
      printf 'apiVersion: v1\nkind: Secret\nmetadata:\n    name: metrics-key\n    namespace: monitoring\ntype: Opaque\nstringData:\n    key: %s\n' "$(cat "$FILE.new")"
    } | sops -e --filename-override "$SECRET" --input-type yaml --output-type yaml /dev/stdin > "$FILE.enc" || stop "sops could not encrypt it, nothing was changed"
    if [ -e "$FILE" ]; then cat "$FILE" >> "$FILE.new"; fi
    mv "$FILE.new" "$FILE"          # both are valid from here on, so it does not matter when git and the clusters follow
    cat "$FILE.enc" > "$SECRET"; chmod 644 "$SECRET"
    echo "✅ New key. Now commit and push $SECRET. When every cluster with monitoring has it: scripts/metrics-key.sh --drop-old";;
  --drop-old)
    [ "$(keys)" -gt 1 ] || stop "There is only one key"
    KUBECTL=(kubectl)
    while IFS= read -r arg; do KUBECTL+=("$arg"); done < <(python3 scripts/settings.py kubectl)
    [ ${#KUBECTL[@]} -gt 1 ] || stop "No cluster configured (environment.json)"
    there="$("${KUBECTL[@]}" --request-timeout=15s -n monitoring get secret metrics-key -o 'jsonpath={.data.key}' | base64 -d)" || stop "The key in the cluster cannot be read"
    [ "$there" = "$(head -1 "$FILE")" ] || stop "The cluster still has the old key"
    head -1 "$FILE" > "$FILE.new"
    mv "$FILE.new" "$FILE"
    echo "✅ Only the new key is valid";;
  *) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0";;
esac
