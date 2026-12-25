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
. scripts/i18n.sh
NAME="${1:-argocd-sops (local-ai-platform lab)}"
command -v sops >/dev/null && command -v gpg >/dev/null || { t "✗ sops/gpg are missing: brew install sops gnupg"; exit 1; }

KUBE=()   # the cluster of this checkout, whatever context is active (scripts/settings.py)
while IFS= read -r arg; do KUBE+=("$arg"); done < <(python3 scripts/settings.py kubectl)
[ ${#KUBE[@]} -gt 0 ] || { echo "✗ No cluster configured (environment.json)" >&2; exit 1; }
kubectl() { command kubectl "${KUBE[@]}" "$@"; }
MARK=local-ai-platform/written-by ME=$(uuidgen)      # every write carries the mark of its run: only an own write is ever taken back
in_secret() {   # version|mark|content; a mark is a UUID, anything else in that annotation was not written here
  kubectl -n argocd get secret sops-gpg -o json | python3 -c 'import json, re, sys
s = json.load(sys.stdin)
mark = (s["metadata"].get("annotations") or {}).get(sys.argv[1], "")
print(s["metadata"]["resourceVersion"], mark if re.fullmatch("[0-9A-Fa-f-]*", mark) else "?", (s.get("data") or {}).get("private.asc", ""), sep="|")' "$MARK"
}
key_fpr() { gpg --batch --show-keys --with-colons 2>/dev/null | awk -F: '/^fpr/{print $10; exit}'; }   # of a key on stdin
FPR=$(gpg --list-keys --with-colons "$NAME" 2>/dev/null | awk -F: '/^fpr/{print $10; exit}' || true)   # none yet: gpg fails, that is fine here
# gpg fails for "no such key" as well as for a broken keyring or agent: only a gpg that works can say there is none
[ -n "$FPR" ] || gpg --batch --list-keys >/dev/null 2>&1 || { t "✗ gpg cannot read the keyring — nothing changed" >&2; exit 1; }
# "No secret" must be an answer of the cluster. An error is not one: a new key would replace the only one that decrypts.
IN_CLUSTER=$(kubectl -n argocd get secret sops-gpg --ignore-not-found -o name) ||
  { t "✗ secret argocd/sops-gpg cannot be queried — nothing changed" >&2; exit 1; }
CLUSTER_FPR="" DATA="" VERSION="" REPLACED=""
if [ -n "$IN_CLUSTER" ]; then
  DATA=$(in_secret) ||
    { t "✗ secret argocd/sops-gpg not readable — nothing changed" >&2; exit 1; }
  IFS='|' read -r VERSION _ DATA <<< "$DATA"
  CLUSTER_FPR=$(printf '%s' "$DATA" | base64 -d 2>/dev/null | key_fpr || true)
  # Empty means damaged only if gpg can read a key at all right now. Otherwise a good one, maybe the only copy, would be replaced
  if [ -z "$CLUSTER_FPR" ] && [ -n "$FPR" ] && [ "$(gpg --batch --armor --export "$FPR" 2>/dev/null | key_fpr || true)" != "$FPR" ]; then
    t "✗ gpg cannot read any key right now, so the one in the secret argocd/sops-gpg cannot be checked — nothing changed" >&2
    exit 1
  fi
fi

store() {   # [version], private key on stdin → secret argocd/sops-gpg in one step. Without a version it must not exist yet, with
  local key body meta=""      # one it is changed only if nobody else did since that version was read. Other fields stay, except
  key=$(base64 | tr -d '\n') && [ -n "$key" ] || return 1      # the plain copy of the key that "kubectl apply" once left in an annotation
  [ -z "${1:-}" ] || meta="\"resourceVersion\":\"$1\","
  printf -v body '{"apiVersion":"v1","kind":"Secret","metadata":{%s"name":"sops-gpg","namespace":"argocd","labels":{"app.kubernetes.io/part-of":"argocd"},"annotations":{%s"%s":"%s"}},"data":{"private.asc":"%s"}}' \
    "$meta" "${1:+\"kubectl.kubernetes.io/last-applied-configuration\":null,}" "$MARK" "$ME" "$key"
  if [ -n "${1:-}" ]; then printf '%s' "$body" | kubectl -n argocd patch secret sops-gpg --type=merge --patch-file=/dev/stdin >/dev/null
  else printf '%s' "$body" | kubectl create -f - >/dev/null; fi
}
restart() { kubectl -n argocd rollout restart deploy/argocd-repo-server >/dev/null && kubectl -n argocd rollout status deploy/argocd-repo-server --timeout=180s >/dev/null; }
put_back() {   # what was there before may still have worked; said only if it is really there again
  local now version mark
  [ -n "$REPLACED" ] && [ -n "$DATA" ] || return 0
  now=$(in_secret) || { t "  Secret not readable, the previous content was NOT put back" >&2; return 0; }
  IFS='|' read -r version mark now <<< "$now"
  [ "$now" != "$DATA" ] || { t "  The secret is unchanged" >&2; return 0; }
  # both have to be ours: the same key with another mark was repaired by another run, another key with our mark by hand
  [ "$mark" = "$ME" ] && [ "$now" = "$(printf '%s\n' "$CLIP" | base64 | tr -d '\n')" ] ||
    { t "  Somebody else changed the secret meanwhile, it stays that way" >&2; return 0; }
  if printf '%s' "$DATA" | base64 -d | store "$version" &&
     now=$(in_secret) && [ "${now##*|}" = "$DATA" ] && restart; then
    t "  The previous content of the secret is back" >&2
  else t "  The previous content of the secret could NOT be put back" >&2; fi
}

if [ -z "$FPR" ] && [ -z "$IN_CLUSTER" ]; then          # fresh setup: make the key, never in the real keyring
  T=$(mktemp -d); chmod 700 "$T"; trap 'gpgconf --homedir "$T" --kill gpg-agent 2>/dev/null; rm -rf "$T"' EXIT
  # Curve 25519 (GnuPG 2.1+): the private part has about 900 characters. RSA has 5100, the notes of a password manager
  # may cut that off without a word (4096), and then the cluster holds the only copy
  GNUPGHOME=$T gpg --batch --passphrase '' --quick-gen-key "$NAME" ed25519 default never 2>/dev/null
  GNUPGHOME=$T gpg --batch --passphrase '' --quick-add-key \
    "$(GNUPGHOME=$T gpg --list-keys --with-colons "$NAME" | awk -F: '/^fpr/{print $10; exit}')" cv25519 encr never 2>/dev/null
  GNUPGHOME=$T gpg --batch --armor --export-secret-keys "$NAME" | store
  GNUPGHOME=$T gpg --batch --armor --export "$NAME" | gpg --batch --import 2>/dev/null
  GNUPGHOME=$T gpg --batch --armor --export-secret-keys "$NAME" | pbcopy
  FPR=$(gpg --list-keys --with-colons "$NAME" | awk -F: '/^fpr/{print $10; exit}')
  t "✓ New key {key} → secret argocd/sops-gpg" key="$FPR"
  t "  The private key is on the clipboard: paste it into the password manager NOW, then: pbcopy </dev/null"
  t "  Then enter {key} in .sops.yaml and run: sops updatekeys secrets/*.enc.yaml" key="$FPR"
elif [ -n "$FPR" ] && [ "$CLUSTER_FPR" = "$FPR" ]; then
  t "✓ secret argocd/sops-gpg exists ({key})" key="$FPR"
elif [ -n "$FPR" ] && [ -n "$CLUSTER_FPR" ]; then      # maybe the only copy of the key the files in secrets/ are encrypted for
  t "✗ The secret argocd/sops-gpg holds another valid key ({found}), expected was {key} — nothing changed." found="$CLUSTER_FPR" key="$FPR" >&2
  t "  First find out which one belongs to the files in secrets/, and save the one from the cluster" >&2
  exit 1
else
  [ -n "$FPR" ] || { t "✗ Public key {name} is missing in the keyring (gpg --import)" name="$NAME"; exit 1; }
  CLIP=$(pbpaste)      # read once: what is checked is what gets stored
  CLIP_FPR=$(printf '%s\n' "$CLIP" | key_fpr || true)
  if ! printf '%s\n' "$CLIP" | grep -q "BEGIN PGP PRIVATE KEY BLOCK" || [ "$CLIP_FPR" != "$FPR" ]; then
    t "✗ secret argocd/sops-gpg is missing or does not match. Copy the private key {key} from the" key="$FPR"
    t "  password manager (entry 'GPG argocd-sops', notes: BEGIN … END PRIVATE KEY BLOCK) and start again."
    exit 1
  fi
  REPLACED=yes      # before the attempt: an error can hide that it was written after all
  printf '%s\n' "$CLIP" | store "$VERSION" || { t "✗ secret argocd/sops-gpg not written" >&2; put_back; exit 1; }
  pbcopy </dev/null
  t "✓ secret argocd/sops-gpg created from the password manager ({key}), clipboard cleared" key="$FPR"
fi
grep -q "$FPR" .sops.yaml || t "⚠ {key} is not in .sops.yaml — ArgoCD cannot decrypt the secrets then" key="$FPR"

# The imported key must really decrypt, not just be there: on 2026-12-24 a fresh pod answered "Bad secret key" for a
# key that worked after a restart (cause unknown); ArgoCD then only shows the app as "Unknown".
decrypts() {
  kubectl -n argocd exec deploy/argocd-repo-server -c argocd-repo-server -- \
    sh -c 'echo ok | gpg --batch --trust-model always -r "$1" -e 2>/dev/null | gpg --batch -d 2>/dev/null' sh "$FPR" | grep -qx ok
}
if ! { kubectl apply --server-side --field-manager=sops-setup -f argocd/repo-server-sops.yaml >/dev/null && restart && decrypts; }; then
  t "✗ The repo server cannot decrypt with {key}" key="$FPR" >&2
  put_back
  exit 1
fi
t "✓ Repo server with KSOPS ({version})" version="$(kubectl -n argocd exec deploy/argocd-repo-server -c argocd-repo-server -- kustomize version)"
