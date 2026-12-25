# Secret Rotation: Gateway API Key

## What
The gateway API key (Open WebUI → gateway) is replaced by the ops agent (`ops/agents/rotate.py`):
- **automatically** in the daily patch run once it is older than 90 days (`OPS_ROTATE_AFTER_DAYS`)
- **on demand** with `ai ops rotate`, e.g. right after a suspected leak

**Several clusters** (more than one cluster key in `.sops.yaml`) use the same gateway key, but a rotation can switch only the
Open WebUI of its own checkout. Hence no automatic rotation then, the report only reminds of it. Run `ai ops rotate` by hand and right
after it enter the first line of the key file in the Open WebUI of every other cluster (Admin → Settings → Connections `…:8083`,
and Documents → token): until then its chats fail with HTTP 401.

There is no downtime for the cluster of the checkout: chats keep working during the whole rotation.

## How it works
The key lives in four places. The agent changes them in this order, and every step that fails undoes the
steps before it:

| Step | Where | What happens |
|------|-------|--------------|
| 1 | Key file `~/Library/Application Support/ai-gateway/api-key` | `new` + `old`. The gateway accepts both (re-read on change, no restart). Local clients send `new` |
| 2 | Git `secrets/gateway-key.enc.yaml` | Re-encrypted with SOPS. Encrypting needs only public keys, so no passphrase. Then commit + push |
| 3 | Cluster secret `ai/gateway-key` | ArgoCD app `secrets` syncs it. Checked, but only a warning if it lags: Open WebUI reads it on a fresh database only |
| 4 | Open WebUI database | Gateway connection key + OCR token set via the admin API, then checked with a real chat through Open WebUI |
| 5 | Key file | Only `new`. The old key is rejected from now on (checked; without proof the report says ❌ and the next patch run rotates again) |

Secrets never show up in logs, reports, `ai ops report --changes` or process arguments. Only fingerprints appear
(first 8 hex digits of the SHA-256).

## One-time setup
The agent needs an Open WebUI admin API key so it can change the two settings in step 4.

1. **Allow API keys, restricted to what the agent needs.** In Open WebUI: Admin Panel → Settings → General:
   - *Enable API Keys*: on
   - *API Key Endpoint Restrictions*: on
   - *Allowed Endpoints*:
     `/openai/config,/openai/config/update,/api/v1/retrieval/config,/api/v1/retrieval/config/update,/api/chat/completions`
2. **Create the key** as the admin user: Settings → Account → API Keys → create. It starts with `sk-`.
3. **Hand it to the agent.** Copy the key with the copy icon next to it (not the masked dots), then run
   `ai ops admin-key`. The command checks the format, tests the key against Open WebUI, stores it in the login
   keychain (`ai-ops-openwebui-admin`) and clears the clipboard. Anything invalid is rejected and the keychain
   stays unchanged. Also keep the key in the password manager.
4. **Check**: `ai ops rotate --dry-run` should report "requirements met".

## Operations
```bash
ai ops rotate --dry-run    # check the preconditions only, change nothing
ai ops rotate              # rotate now
ai ops report --changes                    # history: when, which fingerprints, which commit
cat ops/state/rotation.json            # last rotation (time, commit, fingerprint)
```
The daily report shows under **Secrets → Rotation** whether the next rotation could run: admin key valid, Open WebUI in sync with the gateway, key age. A deleted or replaced admin key therefore shows up as ⚠️ the next day, not when a rotation is due.

**Replaced the admin key?** Copy the new one with the copy icon, then run `ai ops admin-key`.

## When something goes wrong
The agent rolls back on its own and reports **⚠️ rotation … stopped … rolled back** (messages in German after `ai config lang de`). Everything is back on the old
key, nothing to do. Typical causes:

| Report says | Cause | Fix |
|-------------|-------|-----|
| `no Open WebUI admin key in the keychain` | Setup step 3 missing | Do the one-time setup |
| `Open WebUI not reachable or admin key invalid (HTTP 401/403)` | Key deleted/expired, or endpoint not allowed | New key (setup 2–3), check the allowed endpoints |
| `Open WebUI uses another key than the gateway` | Someone changed one side by hand | Set both Open WebUI fields to the first line of the key file |
| `git push failed: …` | Pre-push hook, network | Fix the cause, then `ai ops rotate` |

**❌ "clean-up incomplete … please check!"** means the rollback itself failed. The key file is always back on the old
key. Check these two things by hand:
1. Open WebUI (Admin → Settings → Connections `…:8083`, and Documents → token) must hold the **first line** of
   the key file.
2. `git log -3 -- secrets/gateway-key.enc.yaml`: if the rotation commit is not reverted, run
   `git revert <commit> && git push`.

## Emergency: key leaked
Run `ai ops rotate` right away. Afterwards the leaked key is rejected (HTTP 401).

## New Mac / restore
The key file comes from git (needs your personal GPG passphrase):
```bash
dir=~/Library/Application\ Support/ai-gateway
( umask 077 && mkdir -p "$dir" && tmp=$(mktemp "$dir/.api-key.XXXXXX") && trap 'rm -f "$tmp"' EXIT &&
  sops -d --extract '["stringData"]["api-key"]' secrets/gateway-key.enc.yaml > "$tmp" &&
  grep -Eq '^[0-9a-f]{64}$' "$tmp" && mv "$tmp" "$dir/api-key"
) && echo restored || echo "failed, an existing key file is unchanged"
```
The key goes into a temporary file first: with a wrong passphrase the existing key file stays as it is.

## Not covered
- The Open WebUI admin API key itself: rotate it by hand (setup steps 2–3) when needed.
- GPG keys (SOPS recipients): see the README section *Secrets: SOPS + GnuPG*.
