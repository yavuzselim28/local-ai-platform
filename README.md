# Self-hosted AI Platform on Apple Silicon

[![CI](https://github.com/yavuzselim28/local-ai-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/yavuzselim28/local-ai-platform/actions/workflows/ci.yml)

> A local, private AI platform on a MacBook Pro M5 Pro (64GB RAM): LLMs on Apple Silicon (MLX) behind an AI gateway,
> long-term memory, Open WebUI on Docker Desktop Kubernetes (GitOps with ArgoCD) and automated ops agents.

---

## Architecture

```
Host (macOS, Apple Silicon)
├── MLX model servers   → Qwen3.8-27B (daily, :8081) + Qwen3-Coder-30B (coder, :8082) + Qwen3.8-27B with vision (:8084)
├── AI gateway (:8083)  → one OpenAI-compatible endpoint: routing, policies, guardrails, model lifecycle, memory, OCR
├── MemPalace (:8765)   → long-term memory: past chats recalled and filed by the gateway
└── Ops agents          → launchd: health checks, patching with rollback, release scout, reports

Cluster (docker-desktop)
├── ai                  → Open WebUI (custom Helm chart, login on) — talks to the gateway on the host
├── search              → SearXNG: private web search for Open WebUI (no API key)
├── gateway             → Gateway API with Envoy Gateway (chat.local, argocd.local)
└── argocd              → ArgoCD
```

**Reachable Services:**

| URL | Service |
|-----|---------|
| http://localhost:3000 | Open WebUI (LoadBalancer service, bound on the Mac by Docker Desktop) |
| http://chat.local | Open WebUI via the gateway (`chat-local`) |
| https://argocd.local | ArgoCD, with its own certificate |
| http://127.0.0.1:3002 | Grafana, while `ai grafana` runs |

---

## Stack

| Tool | Purpose |
|------|---------|
| Docker Desktop | Local Kubernetes cluster |
| Helm | Deploys Open WebUI (custom chart) |
| Envoy Gateway | Gateway API, with local DNS via /etc/hosts |
| ArgoCD | GitOps tool, kept patched by the ops agents |
| MLX (mlx_lm.server, mlx_vlm.server, vllm-swift) | Local LLM inference on Apple Silicon (text + images) |
| MemPalace | Local long-term memory (ChromaDB + multilingual EmbeddingGemma), MCP over HTTP |
| Prometheus, Grafana | Monitoring of models, cluster and Mac with dashboards from git ([docs](docs/monitoring.md)) |
| Open WebUI | Chat UI in the cluster, connected to the host models via the gateway |
| launchd | Schedules for the ops agents; keeps MemPalace running |

---

## Getting Started

The repository can live anywhere; the examples use `~/mac-setup`:

```bash
git clone https://github.com/yavuzselim28/local-ai-platform.git ~/mac-setup
cd ~/mac-setup && ./setup-mac.sh
```

---

## Repository Structure

```
local-ai-platform/          # cloned to ~/mac-setup
├── charts/open-webui/values.yaml   # Helm values for Open WebUI
├── charts/gateway/          # Gateway API objects: chat.local, argocd.local
├── charts/monitoring/       # Prometheus, Grafana, dashboards and alert rules
├── secrets/                 # SOPS-encrypted secrets, decrypted by ArgoCD (KSOPS)
├── k8s/
│   └── searxng.yaml                  # SearXNG web search (namespace search)
├── scripts/
│   ├── ai-start.sh          # One command: Docker/K8s, loopback, Open WebUI, both models
│   ├── ui.sh                # How the start looks: logo, aligned lines, closing panel
│   ├── ai_remote.py         # ai remote: Open WebUI on the phone via Tailscale serve
│   ├── ai-qwen.sh           # Daily (:8081, supervised: restarted if it crashes or hangs) + gateway (:8083)
│   ├── gateway/             # AI gateway package: one responsibility per module
│   │   ├── config.py        #   single source of truth: models, ports, sampling, server commands, switches
│   │   ├── routing.py       #   daily vs. coder vs. vision rules, background-task detection (pure functions)
│   │   ├── policies.py      #   request rewriting: sampling, tools, thinking on/off, triage, safety net
│   │   ├── guard.py         #   loop detection, SSE parsing, clean stream termination
│   │   ├── coder.py         #   start coder/vision on demand, unload when idle
│   │   ├── priority.py      #   chats take priority over background tasks during prefill
│   │   ├── watchdog.py      #   detects a hung Daily server and has it restarted
│   │   ├── ocr.py           #   OCR endpoint for Open WebUI (scanned PDFs, images → vision model)
│   │   ├── pdf_pages.py     #   PDF → text or page images (runs in the mlx-vlm venv)
│   │   ├── stats.py         #   JSONL request statistics with rotation
│   │   ├── metrics.py       #   GET /metrics for Prometheus
│   │   ├── upstream.py      #   model server health checks
│   │   ├── memory.py        #   memory via MemPalace: recall before, file after each answer
│   │   ├── stream.py        #   pass an answer on: loop guard, thinking budget, time to first token
│   │   ├── forward.py       #   one request to a model: triage, hung Daily, errors in the middle of an answer
│   │   ├── app.py           #   the parts of a running gateway, put together from the settings
│   │   └── server.py        #   HTTP: check a request, let the parts above work on it
│   ├── ai_gateway.py        # Entry point for the gateway
│   ├── free_ports.py        # stops a previous model server before a start, never another program on the port
│   ├── cluster.sh           # sourced by the scripts: kubectl for the cluster of this checkout
│   ├── quality-check.sh     # all tests, lint and Helm checks (pre-push hook and CI)
│   ├── test_gateway.py      # Tests for routing rules and gateway: all test_gateway_*.py (--live: running stack)
│   ├── ai_stats.py          # Request statistics from the gateway
│   ├── chat.py              # Terminal chat with automatic daily/coder routing
│   ├── start.sh             # Open WebUI + port-forward of the gateway (chat-local)
│   ├── update-openwebui.sh  # Update Open WebUI (GitOps: commit + push → ArgoCD)
│   └── git-hooks/pre-push   # quality-check.sh before every push, release review for tags
├── memory/                  # MemPalace: install.sh + LaunchAgent
├── ops/                     # Ops agents + launchd schedules
├── dotfiles/.zshrc          # Reference ~/.zshrc: old command names as aliases onto ai, completion
├── ruff.toml                # lint rules
└── setup-mac.sh             # Mac bootstrap script
```

---

## Getting Started

```bash
./setup-mac.sh       # Homebrew, CLI tools, Docker Desktop, VS Code, the ai command
./memory/install.sh  # long-term memory (MemPalace) as a LaunchAgent
ai start             # cluster, Open WebUI, both Qwen models
ai chat              # terminal chat (second tab)
```

### The `ai` command

One entry point for everything, like `gh` or `az` (`scripts/ai.py`, linked to `~/.local/bin/ai`):

```bash
ai                       # overview: commands grouped by task, with their subcommands
ai help ops              # a command: subcommands, options, examples
ai help ops rotate          # a subcommand
ai ops rotate --dry-run  # runs it — arguments go to the tool unchanged
ai ops <TAB>             # tab completion with descriptions (zsh)
ai config lang de        # German help, output, reports and completion (default English; AI_LANG=de for one call)
```

| Group | Commands |
|---|---|
| Start and use | `start`, `chat`, `remote` (status · on · off) |
| Memory and stats | `memory` (list · search · show · delete · forget · clear · purge), `stats` |
| Operations | `ops` (status · report · health · patch · approve · rotate · admin-key) |
| Secrets | `secrets` (list · show · edit · updatekeys · setup) |
| Advanced | `test`, `models` (mlx · vllm), `update` (openwebui · all), `chat-local` |

**Single source:** the registry in `scripts/ai.py` drives the overview, the help and the completion. The ops
subcommands come from `ops/cli_spec.py`, which `ops.py` itself uses. `scripts/test_ai_cli.py` checks the registry
against the tools' real argument parsers, the files it points to and `dotfiles/.zshrc`, so it cannot drift.
Completion is dynamic (`ai __complete …`, like cobra-based CLIs): `scripts/completion/ai.zsh` is a thin generated
stub, sourced after `compinit`.
**Languages:** texts are English in the code, marked `_()`/`tr()`/`N_()` (gettext style, `t` in shell scripts through `scripts/i18n.sh`, `scripts/i18n.py`); German lives
in `scripts/locale/de.json`. The tests extract every marked text and fail on a missing or stale translation or
a placeholder mismatch. This covers the CLIs, ops reports, notifications, gateway messages and scripts. Prompts and word
lists for the models stay as they are, and stored values (e.g. `rolled back` in the change history) are always English.
**Old names keep working** as aliases (`ops`, `ai-memory`, `ai-start`, `ai-report`, `sops-setup`, …), generated by
`ai __aliases`.

### GitOps: GitHub → ArgoCD → cluster
Everything in the cluster that belongs to the platform comes from this repo: ArgoCD (`argocd/root.yaml.tmpl`, app of
apps) deploys `charts/open-webui` (Open WebUI), `charts/gateway` (chat.local, argocd.local) and `k8s/` (SearXNG) from `main`, with self-heal. A change is
a commit + push; a rollback is `git revert` + push. Bootstrap once: `argocd/bootstrap.sh`, which points
ArgoCD at the `origin` of this checkout, so a fork or clone follows its own repo.
Envoy Gateway and ArgoCD itself are upstream manifests, kept up to date by the patch agent. In a new cluster both must be there
before the bootstrap; Envoy Gateway also brings the CRDs of the Gateway API:
`kubectl apply --server-side -f https://github.com/envoyproxy/gateway/releases/download/VERSION/install.yaml` (version: `versions.json`).

**A cluster from before v1.11.0** still has ingress-nginx, which is no longer maintained. The order depends on how the cluster gets its version:
main (dev): the steps, then the new version. Releases (prod): step 1, then `ai ops patch`, then step 2. A release only starts while
every app in ArgoCD is Healthy, and without the old controller the old Ingress objects are not.

1. Install Envoy Gateway as above and wait: `kubectl -n envoy-gateway-system rollout status deploy/envoy-gateway`
2. Remove only the controller, its webhook and its service, so that ports 80 and 443 are free. The namespace stays, with everything
   else in it: `kubectl -n ingress-nginx delete deploy/ingress-nginx-controller svc/ingress-nginx-controller` and
   `kubectl delete validatingwebhookconfiguration/ingress-nginx-admission ingressclass/nginx`. Also the two finished jobs of its
   installation, otherwise the way back fails: `kubectl -n ingress-nginx delete job --ignore-not-found ingress-nginx-admission-create ingress-nginx-admission-patch`

ArgoCD does the rest with the new version. Until then only Open WebUI on its own port answers (`http://localhost:3000`).
**The way back:** if ArgoCD already has the new version, first take it back where ArgoCD reads it: on
main `git revert` and push, for a cluster that follows releases a new release with the revert. Checking out an old tag on the Mac
changes nothing in the cluster. If an app is not Healthy, no release starts: point ArgoCD at the old version directly, with
`argocd/bootstrap.sh --revision v1.10.0` in the checkout of that cluster. Then delete the gateway: `kubectl -n argocd delete application gateway` and `kubectl -n gateway delete gateway main`. After that, install the old
controller again: `kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-v1.15.1/deploy/static/provider/cloud/deploy.yaml`
(kind: `provider/kind`).

> Open WebUI stores its model connections in its database; change them under Admin Settings → Connections.

### Secrets: SOPS + GnuPG
Secrets live in git too, encrypted with [SOPS](https://github.com/getsops/sops): only the values are encrypted
(AES-256-GCM), names and structure stay readable. `.sops.yaml` says which GPG key may decrypt which path. ArgoCD's
app `secrets` renders `secrets/` with [KSOPS](https://github.com/viaduct-ai/kustomize-sops) and decrypts on the fly.

- Two keys, as in a team: your **personal key with passphrase** for editing on the Mac (sops asks for the
  passphrase in a pinentry-mac window), and the **box key without passphrase** for ArgoCD. The box key's private part
  is not in the Mac's keyring, only in the secret `argocd/sops-gpg` and in the password manager — a copy of the Mac's
  files alone cannot open `secrets/`.
- `scripts/sops-setup.sh` (idempotent) creates the secret — from the password manager via the clipboard, or a new key
  for a fresh setup — and patches the repo server (`argocd/repo-server-sops.yaml`, server-side apply with its own field
  manager, so ArgoCD updates keep it).
- Edit a secret: `sops secrets/gateway-key.enc.yaml`. New one: write the plain YAML, `sops -e -i` it, add it to
  `secrets/secret-generator.yaml`. Add or remove a person: fingerprint in `.sops.yaml`, then
  `sops updatekeys secrets/*.enc.yaml` — and on removal also change the secrets themselves.
- Several clusters: one key pair per cluster and one rule per path, so each decrypts only its own secrets.

---

## Local LLM Stack (M5 Pro 64GB)

Models run natively on the host via MLX (Apple Silicon GPU, unified memory) — not inside the cluster.

| Role | Model | Port | Memory | Notes |
|------|-------|------|--------|-------|
| Daily | Qwen3.8-27B (MLX 4-bit) | 8081 | ~16GB | General questions, reasoning |
| Coder | Qwen3-Coder-30B-A3B (MLX 4-bit) | 8082 | ~17GB | Code; MoE → fast |
| Vision | Qwen3.8-27B (same checkpoint) on mlx_vlm.server | 8084 | ~16GB | Images: photos, screenshots, handwriting |
| Alternative | Qwen3.8-27B on vllm-swift | 8000 | ~16GB | TurboQuant KV cache, batching (`ai models vllm`) |

The gateway starts the coder on the first coding request and unloads it after 15 minutes idle, and the
vision server on the first request with an image (unloaded after 10 minutes idle), so most of the time only
the daily model (~17GB) is resident. Coder and vision are never loaded together: before one starts, the other is
unloaded (right away if idle, otherwise after its running request), because daily + both + Docker would push the
Mac into swap. Off switch: `QWEN_ONE_ON_DEMAND=0`. mlx_lm.server is text-only (it drops the vision weights); images go to
mlx_vlm.server, which serves the same Qwen3.8 checkpoint with its vision encoder. Images are scaled to at most
4 megapixels (12 MP phone photo: 12 s instead of 54 s, same result). Vision runs without tools, so a follow-up
in an image chat that asks for research ("recherchiere", "such im Internet") goes to daily with web search; the
old images are replaced by a text note, since the earlier vision answer already describes them.

Files: Open WebUI extracts text from uploaded PDFs itself, without OCR, so a scanned PDF came out empty. It now uses
the gateway as its OCR engine for PDFs and images (`POST /layout-parsing`, the PaddleOCR-VL interface): pages with a
text layer are taken as they are, scanned pages are rendered and transcribed by the vision model (handwriting too).
Word, Excel and other files still use Open WebUI's built-in loaders.

### AI gateway (:8083)

Open WebUI talks to one OpenAI-compatible endpoint that offers three models:

| Model | Behaviour |
|-------|-----------|
| `qwen-auto` (default) | Picks daily, coder or vision per message and decides itself whether to think (triage, see below) |
| `qwen-fast` | Daily without thinking — answers start after ~1–2 s |
| `qwen-coder` | Always Qwen3-Coder-30B |

`qwen-daily` and `qwen-vision` are hidden from the model picker but still accepted (ops agents, old chats, tests).
Every request with an image goes to vision, whatever model was picked.

**Model routing** is a fast keyword/pattern score — no model call. Strong signals (code fences, stack traces,
file names, error names, language/tool names, "write a … function") send a message to the coder.
Inside a coding conversation one weak signal is enough to stay there; short follow-ups stay with the previous model.

**Adaptive thinking (triage).** Like frontier models, `qwen-auto` only thinks when a question needs it. The gateway
first asks Daily *without* thinking (temperature 0) to either answer directly, call a tool (e.g. web search), or reply
`[DENKEN]`; in the last case it re-asks *with* thinking. A safety net catches what the model misjudges: questions about
the current state ("still", "today", prices, …) or with two or more numbers never get a direct answer from memory —
unless search results are already in the conversation. Measured: easy questions 0.4–2 s instead of 5–20 s.

**Guards around the model:**
- *Thinking budget* — if the model thinks longer than 60 s, the gateway cuts the thinking and lets it answer
  directly with the reasoning so far.
- *Priority* — Open WebUI's background tasks (titles, tags, follow-ups) run without thinking and wait while a chat is
  being prefilled (new chats: first token after ~5 s instead of ~11 s).
- *Watchdog* — if mlx_lm's generation thread dies (the process stays up but every request fails), the gateway answers
  with a clear 503 and stops the process; `ai-qwen.sh` restarts it (at most 5× in 10 minutes).
- *Loop guard* — stops answers that repeat themselves.

The coder only gets research tools (web search, fetch URL, uploaded files) out of Open WebUI's ~39 built-in tools.

Run `ai dashboard` to open Agent Arcade at http://127.0.0.1:8787 and watch local agent activity and model availability.
The dashboard shows interactive Claude Code status for this account, plus open Codex session files.
Recent Codex activity means a file changed in the last 30 seconds. Only the file metadata is checked.
Tool labels are sampled from running child processes. Short commands can be missed.
The Qwen robot shows current gateway activity and labels the last ten seconds of completed phases separately.
Restart the gateway after upgrading to enable live labels; they also need a gateway key, without one it does not say what it is working on. Older gateways only provide logs and review signals.
During the daily run it shows the current step, for every checkout on this Mac. Runs started with a relative path are not seen.
Activity history stays in the browser tab and resets on reload.
The page needs the token in the address that the command prints or opens, so other accounts of this Mac see nothing. It changes with every start.
Use `ai dashboard --no-open` to skip opening the browser. Ctrl-C in the terminal that started the server stops it.

Use `ai meeting start "Topic"` for a local [meeting room](docs/meeting.md) shared across worktrees. The dashboard shows its latest
messages, and you can write there too. Nobody is woken by a message: Claude Code and Codex read it when they look into the room.

![Agent Arcade](docs/images/arcade-preview.png)

Statistics per request (routing, time to first token, thinking, triage decisions): `ai stats`. Whether the models still answer as well
and as fast after an update: `ai eval` (see [ops/README.md](ops/README.md#do-the-models-still-answer-as-well)).

**API key.** Every request except `/health` needs `Authorization: Bearer <key>` (Open WebUI's OCR sends
`token <key>`), otherwise 401 — so the user header for per-user memory can be trusted. The key file
`~/Library/Application Support/ai-gateway/api-key` holds one key per line (first = current, all accepted) and is
re-read on change, no restart. ai chat, the ops agents and the live tests send its first line; Open WebUI gets the
key from the SOPS secret (`openWebui.gatewayKeySecret`, `$(GATEWAY_KEY)`) and stores it in its database. Without a
key file the gateway is open (single-user Mac only). **Rotation:** automatically every 90 days or `ai ops rotate`,
without downtime — [docs/runbooks/secret-rotation.md](docs/runbooks/secret-rotation.md).

### Memory (MemPalace, :8765)

The local AI remembers earlier chats. [MemPalace](https://github.com/MemPalace/mempalace) runs as a
LaunchAgent on loopback only and stores every exchange verbatim (wing `chats`, room `daily`/`coder`).

- **Recall:** before each answer the gateway searches the palace with the latest user message and adds up to
  three close matches (cosine distance ≤ 0.45) to the system prompt. Works across German, Turkish and English
  (EmbeddingGemma).
- **Filing:** after each answer the gateway files question + answer in the background. Open WebUI's background
  tasks (titles, tags, follow-ups) and one-word messages are skipped.
- **Why the gateway and not MCP tools in Open WebUI:** local models call tools unreliably, and 47 tool
  schemas would bloat every prompt.
- **One memory per user:** Open WebUI sends the user id (`ENABLE_FORWARD_USER_INFO_HEADERS`, header
  `X-OpenWebUI-User-Id`); every user gets an own wing `chats-<id>`, so memories never cross between people
  sharing the box. The owner keeps the wing `chats`: put their Open WebUI user id in
  `~/Library/Application Support/ai-gateway/memory-owner` (or `QWEN_MEMORY_OWNER`). Requests without a user
  (ai chat, scripts) use `chats` too; `QWEN_MEMORY_REQUIRE_USER=1` gives them no memory instead. The header is
  only trustworthy with the gateway's API key (see AI gateway) or when nobody else can reach the gateway. `ai memory` shows only `chats`.
- If MemPalace is down, chats simply run without memory. Off switch: `QWEN_MEMORY=0`; per request the header
  `X-Qwen-Memory: off` (used by the live tests and the ops agents, so their traffic never lands in memory).
- Inspect and clean up with `ai memory` (`scripts/memory_cli.py`): overview, `list`, `search "…"`, `show ID`,
  `delete ID`, `forget "topic"` (pick matches by number), `clear` (everything, backup first),
  `purge` (rebuilds the palace so traces of deleted memories are gone from disk too).
  Backups: on every (daily) run of the patch agent (`~/Backups/mempalace-*.tar.gz`).

### Web Search (SearXNG)
SearXNG runs in the cluster (`k8s/searxng.yaml`, namespace `search`, only reachable inside the cluster).
Open WebUI uses it via `http://searxng.search.svc.cluster.local:8080/search?q=<query>` — toggle web search
per chat with the globe icon. `ai start` deploys it if missing; the health agent checks it.

### Phone Access (Tailscale)
`ai remote on` publishes Open WebUI with `tailscale serve` at `https://<mac>.<tailnet>.ts.net:8443` — reachable
only from devices in your Tailscale network, as its access rules allow (no `funnel`, nothing public). It refuses to turn on while Tailscale
is logged out, HTTPS certificates are off, Open WebUI has no login, or the default password is unchanged.
Port 8443, not 443: Docker Desktop binds `*:443` for the LoadBalancer of the gateway and would catch the connections.

---

## Ops Agents

A small "ops team" keeps the local setup patched and healthy. Fixed, tested procedures do the work;
the local LLM only summarizes. Scheduled via launchd (daily 9:30, and on login
to catch up runs missed while the Mac was off).

| Agent | Task |
|-------|------|
| Health | Docker/K8s, pod restarts, disk/swap/RAM, AI stack incl. memory, secrets (rotation ready: admin key valid, Open WebUI in sync), repo state, available updates — read-only |
| Patch | One daily run: Homebrew incl. Docker Desktop, Open WebUI (DB backup → commit + push → ArgoCD → check → `git revert`), mlx-lm (tested via test stack), MemPalace (backup every run; update → check → rollback of version and data), ArgoCD/Envoy Gateway: patches always, minor/major versions automatically when the scout finds nothing affecting this setup, otherwise queued for `ai ops approve` (y/n) — all with rollback |
| Rotation | Gateway API key: every 90 days in the patch run or `ai ops rotate`, without downtime (key file new+old → SOPS commit → ArgoCD → Open WebUI admin API → chat check → old key rejected), rollback on every step, only fingerprints in reports |
| Recovery | Daily backup of Open WebUI; once a week (or `ai ops recovery`) it starts Open WebUI and MemPalace with copies of their newest backups to prove that they can be used |
| Scan | Once a week (or `ai ops scan`): known vulnerabilities in images and AI programs with grype; warns only about what is exploited or likely to be |
| Scout | Reads release notes between installed and latest version with the local model: security fixes, breaking changes, and whether they affect the configuration actually in use |
| Reporter | Markdown report + macOS notification |

```bash
ai ops                                       # overview (old names: ops, ops-status)
ai ops report                                # what the agents did since you last looked (old: ai-report)
ai ops approve                               # review queued major updates, approve with y/n
ai ops patch --dry-run                       # what the daily run would do
./ops/install-launchd.sh                     # install the schedule
```

Details: [ops/README.md](ops/README.md)

---

## Quality

Run `ai quality` for a local Qwen review of the latest commit, `ai quality --full` for a Codex review of
tracked source files, and `ai quality --status` for the latest report and current HEAD approval.
`ai quality --release` runs offline checks and required subscription reviews on a clean commit. `ai quality --accept` records why a
critical finding is a tolerable risk. High findings are listed but do not block.
`ai quality --risks` lists what is still open and what was accepted, `ai quality --decide` goes through it.
Pushing a new `vX.Y.Z` tag runs the same gate automatically. See the [quality runbook](docs/runbooks/quality.md)
for login, exclusions, weekly scheduling and the shared approval directory.

- Commit checks read the index. Branch pushes test the exact outgoing commit with all offline checks.
- CI uses `scripts/quality-check.sh` for the offline suites, Ruff, Helm and shell syntax. No model credentials are needed in CI.
- The release agent verifies the remote tag and checks the corresponding local approval before changing the cluster.
- Code comments and documentation are in English. Everything the user sees is available in English and German.

---

## Persistent Storage

| Component | PVC | Size | Contents |
|-----------|-----|------|----------|
| Open WebUI | open-webui-data (namespace ai) | 2Gi | Chats, settings, uploads |
| MemPalace (host) | `~/.mempalace` | — | Long-term memory of the local AI |

---

## Skills Demonstrated

- Kubernetes — Helm deployments with probes, PVCs and resource limits; Gateway API
- Local LLM — MLX inference on Apple Silicon behind a custom LLM gateway: model routing, adaptive thinking with
  a safety net, thinking budget, on-demand model loading, self-healing watchdog, OCR via a vision model and
  gateway-side long-term memory (MemPalace)
- Ops automation — scheduled health checks and patching with backup, tests and automatic rollback

---

## Author

Yavuz — Cloud Platform Engineer

---

## License

© 2026 Yavuz Selim Topcu. [All rights reserved.](LICENSE)

Software and models of others keep their own licenses: [docs/third-party.md](docs/third-party.md).
