#!/usr/bin/env bash
# SOPS + GnuPG for ArgoCD, idempotent (safe to run again, e.g. after reinstalling ArgoCD or Docker Desktop):
#   1. Secret argocd/sops-gpg with the private part of the box key "argocd-sops (…)" (no passphrase: the repo server
#      must decrypt unattended). That private key is NOT kept in the Mac's keyring — only in the cluster and in the
#      password manager. If the secret is missing, copy the key from the password manager first (it is read from
#      the clipboard, checked against the fingerprint and the clipboard is cleared).
#      No key at all yet (fresh setup): a new one is made in a throwaway keyring and put on the clipboard for the
#      password manager; its public part goes into the keyring — add the fingerprint to .sops.yaml.
#   2. Repo server with KSOPS + the key (argocd/repo-server-sops.yaml, server-side apply as "sops-setup").
# Editing secrets on the Mac uses your personal key with passphrase (.sops.yaml lists both).
# Usage: scripts/sops-setup.sh [key name]   (default: "argocd-sops (local-ai-platform lab)")
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
NAME="${1:-argocd-sops (local-ai-platform lab)}"
command -v sops >/dev/null && command -v gpg >/dev/null || { echo "✗ sops/gpg fehlen: brew install sops gnupg"; exit 1; }

KUBE=()   # the cluster of this checkout, whatever context is active (scripts/settings.py)
while IFS= read -r arg; do KUBE+=("$arg"); done < <(python3 scripts/settings.py kubectl)
[ ${#KUBE[@]} -gt 0 ] || { echo "✗ No cluster configured (environment.json)" >&2; exit 1; }
kubectl() { command kubectl "${KUBE[@]}" "$@"; }
in_secret() { kubectl -n argocd get secret sops-gpg -o jsonpath='{.data.private\.asc}'; }
key_fpr() { gpg --batch --show-keys --with-colons 2>/dev/null | awk -F: '/^fpr/{print $10; exit}'; }   # of a key on stdin
FPR=$(gpg --list-keys --with-colons "$NAME" 2>/dev/null | awk -F: '/^fpr/{print $10; exit}' || true)   # none yet: gpg fails, that is fine here
# "No secret" must be an answer of the cluster. An error is not one: a new key would replace the only one that decrypts.
IN_CLUSTER=$(kubectl -n argocd get secret sops-gpg --ignore-not-found -o name) ||
  { echo "✗ Secret argocd/sops-gpg nicht abfragbar — nichts geändert" >&2; exit 1; }
CLUSTER_FPR="" DATA="" REPLACED=""
if [ -n "$IN_CLUSTER" ]; then
  DATA=$(in_secret) ||
    { echo "✗ Secret argocd/sops-gpg nicht lesbar — nichts geändert" >&2; exit 1; }
  CLUSTER_FPR=$(printf '%s' "$DATA" | base64 -d 2>/dev/null | key_fpr || true)      # empty: damaged
fi

store() {   # create|apply, private key on stdin → secret argocd/sops-gpg in one step; "create" fails if there is one by now
  kubectl -n argocd create secret generic sops-gpg --from-file=private.asc=/dev/stdin --dry-run=client -o yaml \
    | kubectl label --local -f - app.kubernetes.io/part-of=argocd -o yaml | kubectl "$1" -f - >/dev/null
}
restart() { kubectl -n argocd rollout restart deploy/argocd-repo-server >/dev/null && kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=180s >/dev/null; }
put_back() {   # what was there before may still have worked; said only if it is really there again
  local now
  [ -n "$REPLACED" ] && [ -n "$DATA" ] || return 0
  now=$(in_secret) || { echo "  Secret nicht lesbar, der vorige Inhalt ist NICHT zurückgespielt" >&2; return 0; }
  [ "$now" != "$DATA" ] || { echo "  Das Secret ist unverändert" >&2; return 0; }
  [ "$now" = "$(printf '%s\n' "$CLIP" | base64 | tr -d '\n')" ] ||
    { echo "  Das Secret hat inzwischen jemand anderes geändert, es bleibt so" >&2; return 0; }
  if printf '%s' "$DATA" | base64 -d | store apply &&
     [ "$(in_secret)" = "$DATA" ] && restart; then
    echo "  Der vorige Inhalt des Secrets ist zurück" >&2
  else echo "  Der vorige Inhalt des Secrets ließ sich NICHT zurückspielen" >&2; fi
}

if [ -z "$FPR" ] && [ -z "$IN_CLUSTER" ]; then          # fresh setup: make the key, never in the real keyring
  T=$(mktemp -d); chmod 700 "$T"; trap 'gpgconf --homedir "$T" --kill gpg-agent 2>/dev/null; rm -rf "$T"' EXIT
  # RSA: readable by every GnuPG 2.x, whatever version the repo server ships
  GNUPGHOME=$T gpg --batch --passphrase '' --quick-gen-key "$NAME" rsa3072 default never 2>/dev/null
  GNUPGHOME=$T gpg --batch --passphrase '' --quick-add-key \
    "$(GNUPGHOME=$T gpg --list-keys --with-colons "$NAME" | awk -F: '/^fpr/{print $10; exit}')" rsa3072 encr never 2>/dev/null
  GNUPGHOME=$T gpg --batch --armor --export-secret-keys "$NAME" | store create
  GNUPGHOME=$T gpg --batch --armor --export "$NAME" | gpg --batch --import 2>/dev/null
  GNUPGHOME=$T gpg --batch --armor --export-secret-keys "$NAME" | pbcopy
  FPR=$(gpg --list-keys --with-colons "$NAME" | awk -F: '/^fpr/{print $10; exit}')
  echo "✓ Neuer Schlüssel $FPR → Secret argocd/sops-gpg"
  echo "  Der private Schlüssel liegt in der Zwischenablage: JETZT in den Passwortmanager einfügen, dann: pbcopy </dev/null"
  echo "  Danach $FPR in .sops.yaml eintragen und: sops updatekeys secrets/*.enc.yaml"
elif [ -n "$FPR" ] && [ "$CLUSTER_FPR" = "$FPR" ]; then
  echo "✓ Secret argocd/sops-gpg vorhanden ($FPR)"
elif [ -n "$FPR" ] && [ -n "$CLUSTER_FPR" ]; then      # maybe the only copy of the key the files in secrets/ are encrypted for
  echo "✗ Im Secret argocd/sops-gpg liegt ein anderer gültiger Schlüssel ($CLUSTER_FPR), erwartet war $FPR — nichts geändert." >&2
  echo "  Erst klären, welcher zu den Dateien in secrets/ gehört, und den aus dem Cluster sichern" >&2
  exit 1
else
  [ -n "$FPR" ] || { echo "✗ Öffentlicher Schlüssel \"$NAME\" fehlt im Schlüsselbund (gpg --import)"; exit 1; }
  CLIP=$(pbpaste)      # read once: what is checked is what gets stored
  CLIP_FPR=$(printf '%s\n' "$CLIP" | key_fpr || true)
  if ! printf '%s\n' "$CLIP" | grep -q "BEGIN PGP PRIVATE KEY BLOCK" || [ "$CLIP_FPR" != "$FPR" ]; then
    echo "✗ Secret argocd/sops-gpg fehlt oder passt nicht. Kopiere den privaten Schlüssel $FPR aus dem"
    echo "  Passwortmanager (Eintrag \"GPG argocd-sops\", Notizen: BEGIN … END PRIVATE KEY BLOCK) und starte erneut."
    exit 1
  fi
  how=create; [ -z "$IN_CLUSTER" ] || how=apply
  REPLACED=yes      # before the attempt: an error can hide that it was written after all
  printf '%s\n' "$CLIP" | store $how || { echo "✗ Secret argocd/sops-gpg nicht geschrieben" >&2; put_back; exit 1; }
  pbcopy </dev/null
  echo "✓ Secret argocd/sops-gpg aus dem Passwortmanager angelegt ($FPR), Zwischenablage geleert"
fi
grep -q "$FPR" .sops.yaml || echo "⚠ $FPR steht nicht in .sops.yaml — ArgoCD kann die Secrets dann nicht entschlüsseln"

# The imported key must really decrypt, not just be there: on 2026-12-24 a fresh pod answered "Bad secret key" for a
# key that worked after a restart (cause unknown); ArgoCD then only shows the app as "Unknown".
decrypts() {
  kubectl -n argocd exec deploy/argocd-repo-server -c argocd-repo-server -- \
    sh -c 'echo ok | gpg --batch --trust-model always -r "$1" -e 2>/dev/null | gpg --batch -d 2>/dev/null' sh "$FPR" | grep -qx ok
}
if ! { kubectl apply --server-side --field-manager=sops-setup -f argocd/repo-server-sops.yaml >/dev/null && restart && decrypts; }; then
  echo "✗ Der Repo-Server kann mit $FPR nicht entschlüsseln" >&2
  put_back
  exit 1
fi
echo "✓ Repo-Server mit KSOPS ($(kubectl -n argocd exec deploy/argocd-repo-server -c argocd-repo-server -- kustomize version))"
