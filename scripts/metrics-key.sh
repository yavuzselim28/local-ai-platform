#!/usr/bin/env bash
# The key Prometheus reads /metrics of the AI gateway with (docs/monitoring.md): on this Mac and, encrypted, in git.
#   scripts/metrics-key.sh              make a new one; the old one stays valid as well
#   scripts/metrics-key.sh --drop-old   remove the old one, once the cluster of this checkout has the new one
#   scripts/metrics-key.sh --undo       keep only the one this cluster has, if a change was interrupted or thrown away
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SECRET=secrets/metrics-key.enc.yaml
FILE="$HOME/Library/Application Support/ai-gateway/metrics-key"
stop() { echo "✗ $1" >&2; exit 1; }
keys() { if [ -e "$FILE" ]; then grep -c . "$FILE" || true; else echo 0; fi; }
in_cluster() {
  local kubectl=(kubectl) arg
  while IFS= read -r arg; do kubectl+=("$arg"); done < <(python3 scripts/settings.py kubectl)
  [ ${#kubectl[@]} -gt 1 ] || return 1
  "${kubectl[@]}" --request-timeout=15s -n monitoring get secret metrics-key -o 'jsonpath={.data.key}' | base64 -d
}
case "${1:-}" in
  ""|--drop-old|--undo) ;;
  *) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit;;
esac
mkdir -p "$(dirname "$FILE")"
mkdir "$FILE.lock" 2>/dev/null || stop "Another call is changing the key. If not, delete the folder: $FILE.lock"
trap 'rm -f "$FILE.new" "$SECRET.new"; rmdir "$FILE.lock"' EXIT
if [ -z "${1:-}" ]; then
  [ "$(keys)" -le 1 ] || stop "The last change is not finished: scripts/metrics-key.sh --drop-old (or --undo)"
  openssl rand -hex 32 > "$FILE.new"
  grep -Eqx '[0-9a-f]{64}' "$FILE.new" || stop "No key was made"
  # beside its place in git, so a full disk or missing rights show before anything changes
  { grep '^#' "$SECRET" 2>/dev/null || true
    printf 'apiVersion: v1\nkind: Secret\nmetadata:\n    name: metrics-key\n    namespace: monitoring\ntype: Opaque\nstringData:\n    key: %s\n' "$(cat "$FILE.new")"
  } | sops -e --filename-override "$SECRET" --input-type yaml --output-type yaml /dev/stdin > "$SECRET.new" || stop "It could not be encrypted, nothing was changed"
  chmod 644 "$SECRET.new"
  if [ -e "$FILE" ]; then cat "$FILE" >> "$FILE.new"; fi
  mv "$FILE.new" "$FILE"          # both are valid from here on, so it does not matter when git and the clusters follow
  mv "$SECRET.new" "$SECRET"
  echo "✅ New key. Now commit and push $SECRET. When every cluster with monitoring has it: scripts/metrics-key.sh --drop-old"
else
  [ "$(keys)" -gt 1 ] || stop "There is only one key"
  there="$(in_cluster)" || stop "The key in the cluster cannot be read"
  if [ "$1" = --drop-old ]; then
    [ "$there" = "$(head -1 "$FILE")" ] || stop "The cluster still has the old key"
  fi
  grep -Fx -m 1 -f <(printf '%s\n' "$there") "$FILE" > "$FILE.new" || stop "The cluster has neither of the two keys, nothing was changed"
  mv "$FILE.new" "$FILE"
  echo "✅ Only the key of the cluster is valid"
fi
