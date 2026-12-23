#!/usr/bin/env bash
# SOPS + GnuPG for ArgoCD, idempotent (safe to run again, e.g. after reinstalling ArgoCD or Docker Desktop):
#   1. GPG key "argocd-sops (…)" in the local keyring — created without passphrase if missing (the repo server
#      must decrypt unattended). Its fingerprint must be the one in .sops.yaml.
#   2. Secret argocd/sops-gpg with the private key (piped straight into the cluster, never written to disk or git).
#   3. Repo server with KSOPS + the key (argocd/repo-server-sops.yaml, server-side apply as "sops-setup").
# Usage: scripts/sops-setup.sh [key name]   (default: "argocd-sops (local-ai-platform lab)")
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
NAME="${1:-argocd-sops (local-ai-platform lab)}"
command -v sops >/dev/null && command -v gpg >/dev/null || { echo "✗ sops/gpg fehlen: brew install sops gnupg"; exit 1; }

fpr() { gpg --list-secret-keys --with-colons "$NAME" 2>/dev/null | awk -F: '/^fpr/{print $10; exit}'; }
if [ -z "$(fpr)" ]; then
  gpg --batch --passphrase '' --quick-gen-key "$NAME" default default never
  echo "✓ GPG-Schlüssel erzeugt: $(fpr) — in .sops.yaml eintragen und die Secrets neu verschlüsseln (sops updatekeys)"
fi
FPR=$(fpr)
grep -q "$FPR" .sops.yaml || echo "⚠ $FPR steht nicht in .sops.yaml — ArgoCD kann die Secrets dann nicht entschlüsseln"

gpg --batch --armor --export-secret-keys "$FPR" | kubectl -n argocd create secret generic sops-gpg \
  --from-file=private.asc=/dev/stdin --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n argocd label secret sops-gpg app.kubernetes.io/part-of=argocd --overwrite >/dev/null
echo "✓ Secret argocd/sops-gpg"

kubectl apply --server-side --field-manager=sops-setup -f argocd/repo-server-sops.yaml >/dev/null
kubectl -n argocd rollout restart deploy/argocd-repo-server >/dev/null   # re-imports a changed key
kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=180s >/dev/null
echo "✓ Repo-Server mit KSOPS ($(kubectl -n argocd exec deploy/argocd-repo-server -c argocd-repo-server -- kustomize version))"
echo "  Sichere den privaten Schlüssel (ohne ihn ist secrets/ nicht mehr lesbar):"
echo "  gpg --armor --export-secret-keys $FPR > <sicherer Ort>"
