# Local Kubernetes Platform

> Platform engineering lab on a MacBook Pro M5 Pro (64GB RAM): Docker Desktop Kubernetes with
> Open WebUI, local LLMs on Apple Silicon (MLX) behind a routing proxy, and automated ops agents.

---

## Architecture

```
Host (macOS, Apple Silicon)
├── MLX model servers   → Qwen3.8-27B (daily, :8081) + Qwen3-Coder-30B (coder, :8082) + Qwen3.8-27B with vision (:8084)
├── Router (:8083)      → OpenAI-compatible endpoint: qwen-auto / qwen-daily / qwen-coder / qwen-vision
├── MemPalace (:8765)   → long-term memory: past chats recalled and filed by the router
└── Ops agents          → launchd: health checks, patching with rollback, release scout, reports

Cluster (docker-desktop)
├── phoenix             → Open WebUI (custom Helm chart, login on) — talks to the router on the host
├── search              → SearXNG: private web search for Open WebUI (no API key)
├── ingress-nginx       → NGINX Ingress Controller (ollama.local, argocd.local)
└── argocd              → ArgoCD
```

**Reachable Services:**

| URL | Service |
|-----|---------|
| http://localhost:3000 | Open WebUI (port-forward, started by `ai-start`) |
| http://ollama.local | Open WebUI via Ingress (`ollama-start`) |
| http://argocd.local | ArgoCD |

---

## Stack

| Tool | Purpose |
|------|---------|
| Docker Desktop | Local Kubernetes cluster |
| Helm | Deploys Open WebUI (custom chart) |
| NGINX Ingress | Ingress controller with local DNS via /etc/hosts |
| ArgoCD | GitOps tool, kept patched by the ops agents |
| MLX (mlx_lm.server, mlx_vlm.server, vllm-swift) | Local LLM inference on Apple Silicon (text + images) |
| MemPalace | Local long-term memory (ChromaDB + multilingual EmbeddingGemma), MCP over HTTP |
| Open WebUI | Chat UI in the cluster, connected to the host models via the router |
| launchd | Schedules for the ops agents; keeps MemPalace and the Open WebUI port-forward running |

---

## Repository Structure

```
mac-setup/
├── charts/ollama/values.yaml   # Helm values for Open WebUI
├── k8s/
│   ├── ollama-ingress-phoenix.yaml   # Ingress ollama.local → Open WebUI
│   └── searxng.yaml                  # SearXNG web search (namespace search)
├── scripts/
│   ├── ai-start.sh          # One command: Docker/K8s, loopback, Open WebUI port-forward, both models
│   ├── ai_remote.py         # ai-remote: Open WebUI on the phone via Tailscale serve
│   ├── ai-qwen.sh           # Daily (:8081) + coder (:8082) on mlx_lm.server + router (:8083)
│   ├── qwen/                # Router package: one responsibility per module
│   │   ├── config.py        #   single source of truth: models, ports, sampling, server commands
│   │   ├── routing.py       #   daily vs. coder rules (pure functions)
│   │   ├── policies.py      #   request rewriting before forwarding (pure function)
│   │   ├── guard.py         #   loop detection + clean stream termination
│   │   ├── coder.py         #   start coder on demand, unload when idle
│   │   ├── stats.py         #   JSONL request statistics with rotation
│   │   ├── upstream.py      #   model server health checks
│   │   ├── memory.py        #   memory via MemPalace: recall before, file after each answer
│   │   └── server.py        #   HTTP router (orchestration only)
│   ├── qwen_router.py       # Entry point for the router
│   ├── test_router.py       # Tests for routing rules and router (--live against the running stack)
│   ├── ai_stats.py          # Request statistics from the router
│   ├── chat.py              # Terminal chat with automatic daily/coder routing
│   ├── port-forward.sh      # Open WebUI → localhost:3000 (LaunchAgent)
│   ├── start.sh             # Open WebUI + ingress port-forward (ollama-start)
│   └── update-openwebui.sh  # Update Open WebUI (GitOps: commit + push → ArgoCD)
├── memory/                  # MemPalace: install.sh + LaunchAgent
├── ops/                     # Ops agents + launchd schedules
├── dotfiles/.zshrc          # Aliases with descriptions (source for ai-help)
├── setup-mac.sh             # Mac bootstrap script
├── SYSTEM_CONTEXT.md        # Current state of the whole local setup (German)
└── MLX_CONTEXT.md           # MLX inference stack details (German)
```

---

## Getting Started

```bash
./setup-mac.sh     # Homebrew, CLI tools, Docker Desktop, VS Code, aliases
ai-help            # list of all commands; ai-help NAME shows a command's help (starts nothing)
./memory/install.sh  # long-term memory (MemPalace) as a LaunchAgent
ai-start           # cluster, Open WebUI port-forward, both Qwen models
ai-chat            # terminal chat (second tab)
ollama-start       # optional: Open WebUI via http://ollama.local
```

Update Open WebUI:

```bash
update-openwebui   # sets the version in charts/ollama/values.yaml, commits + pushes → ArgoCD rolls it out
```

### GitOps: GitHub → ArgoCD → cluster
Everything in the cluster that belongs to the platform comes from this repo: ArgoCD (`argocd/root.yaml`, app of
apps) deploys `charts/ollama` (Open WebUI) and `k8s/` (ingresses, SearXNG) from `main`, with self-heal. A change is
a commit + push; a rollback is `git revert` + push. Bootstrap once: `kubectl apply -f argocd/root.yaml`.
ingress-nginx and ArgoCD itself are upstream manifests, kept up to date by the patch agent.

> Open WebUI stores its model connections in its database; change them under Admin Settings → Connections.

---

## Local LLM Stack (M5 Pro 64GB)

Models run natively on the host via MLX (Apple Silicon GPU, unified memory) — not inside the cluster.

| Role | Model | Port | Memory | Notes |
|------|-------|------|--------|-------|
| Daily | Qwen3.8-27B (MLX 4-bit) | 8081 | ~16GB | General questions, reasoning |
| Coder | Qwen3-Coder-30B-A3B (MLX 4-bit) | 8082 | ~17GB | Code; MoE → fast |
| Vision | Qwen3.8-27B (same checkpoint) on mlx_vlm.server | 8084 | ~16GB | Images: photos, screenshots, handwriting |
| Alternative | Qwen3.8-27B on vllm-swift | 8000 | ~16GB | TurboQuant KV cache, batching (`ai-qwen-vllm`) |

The router starts the coder on the first coding request and unloads it after 15 minutes idle, and the
vision server on the first request with an image (unloaded after 10 minutes idle), so most of the time only
the daily model (~17GB) is resident. mlx_lm.server is text-only (it drops the vision weights); images go to
mlx_vlm.server, which serves the same Qwen3.8 checkpoint with its vision encoder. Images are scaled to at most
4 megapixels (12 MP phone photo: 12 s instead of 54 s, same result).

Files: Open WebUI extracts text from uploaded PDFs itself, without OCR, so a scanned PDF came out empty. It now uses
the router as its OCR engine for PDFs and images (`POST /layout-parsing`, the PaddleOCR-VL interface): pages with a
text layer are taken as they are, scanned pages are rendered and transcribed by the vision model (handwriting too).
Word, Excel and other files still use Open WebUI's built-in loaders.

### Router (:8083)

Open WebUI talks to one OpenAI-compatible endpoint that offers three models:

| Model | Behaviour |
|-------|-----------|
| `qwen-auto` | Picks daily or coder per message |
| `qwen-daily` | Always Qwen3.8-27B |
| `qwen-coder` | Always Qwen3-Coder-30B |
| `qwen-vision` | Qwen3.8-27B with vision. **Every request with an image goes here**, whatever model was picked |

Routing is a fast keyword/pattern score — no model call. Strong signals (code fences, stack traces,
file names, error names, language/tool names, "write a … function") send a message to the coder.
Inside a coding conversation one weak signal is enough to stay there. Short follow-ups ("make it
shorter", "jetzt mit Tests") stay with the previous model; a short standalone question goes back to daily.
Open WebUI's background tasks (titles, tags, search queries) always go to daily, so they never load the coder.
The coder only gets research tools (web search, fetch URL, uploaded files) out of Open WebUI's ~39 built-in tools.
The router also adds a loop guard for streaming answers and logs request statistics (`ai-stats`).
Tests: `ai-test` (add `--live` to test against the running stack).

### Memory (MemPalace, :8765)

The local AI remembers earlier chats. [MemPalace](https://github.com/MemPalace/mempalace) runs as a
LaunchAgent on loopback only and stores every exchange verbatim (wing `chats`, room `daily`/`coder`).

- **Recall:** before each answer the router searches the palace with the latest user message and adds up to
  three close matches (cosine distance ≤ 0.45) to the system prompt. Works across German, Turkish and English
  (EmbeddingGemma).
- **Filing:** after each answer the router files question + answer in the background. Open WebUI's background
  tasks (titles, tags, follow-ups) and one-word messages are skipped.
- **Why the router and not MCP tools in Open WebUI:** local models call tools unreliably, and 47 tool
  schemas would bloat every prompt.
- If MemPalace is down, chats simply run without memory. Off switch: `QWEN_MEMORY=0`; per request the header
  `X-Qwen-Memory: off` (used by the live tests and the ops agents, so their traffic never lands in memory).
- Inspect and clean up with `ai-memory` (`scripts/memory_cli.py`): overview, `list`, `search "…"`, `show ID`,
  `delete ID`, `forget "topic"` (pick matches by number), `clear` (everything, backup first),
  `purge` (rebuilds the palace so traces of deleted memories are gone from disk too).
  Backups: weekly by the patch agent (`~/Backups/mempalace-*.tar.gz`).

### Web Search (SearXNG)
SearXNG runs in the cluster (`k8s/searxng.yaml`, namespace `search`, only reachable inside the cluster).
Open WebUI uses it via `http://searxng.search.svc.cluster.local:8080/search?q=<query>` — toggle web search
per chat with the globe icon. `ai-start` deploys it if missing; the health agent checks it.

### Phone Access (Tailscale)
`ai-remote on` publishes Open WebUI with `tailscale serve` at `https://<mac>.<tailnet>.ts.net:8443` — reachable
only from your own Tailscale devices (no `funnel`, nothing public). It refuses to turn on while Tailscale
is logged out, HTTPS certificates are off, Open WebUI has no login, or the default password is unchanged.
Port 8443, not 443: Docker Desktop binds `*:443` for the ingress-nginx LoadBalancer and would catch the connections.

---

## Ops Agents

A small "ops team" keeps the local setup patched and healthy. Fixed, tested procedures do the work;
the local LLM only summarizes. Scheduled via launchd (daily 9:30, weekly Sunday 10:00, and on login
to catch up runs missed while the Mac was off).

| Agent | Task |
|-------|------|
| Health | Docker/K8s, pod restarts, disk/swap/RAM, AI stack incl. memory, repo state, available updates — read-only |
| Patch | Daily: Homebrew. Weekly: Docker Desktop, Open WebUI (DB backup → commit + push → ArgoCD → check → `git revert`), mlx-lm (tested via test stack), MemPalace (backup every week; update → check → rollback of version and data), ArgoCD/ingress-nginx patch releases with rollback |
| Scout | Reads release notes between installed and latest version: security fixes, breaking changes |
| Reporter | Markdown report + macOS notification |

```bash
ops status                                   # overview (also: ops-status)
ops patch --weekly --dry-run                 # what Sunday's run would do
./ops/install-launchd.sh                     # install schedules
```

Details: [ops/README.md](ops/README.md)

---

## Persistent Storage

| Component | PVC | Size | Contents |
|-----------|-----|------|----------|
| Open WebUI | ollama-app-webui-pvc | 2Gi | Chats, settings, uploads |
| MemPalace (host) | `~/.mempalace` | — | Long-term memory of the local AI |

---

## Skills Demonstrated

- Kubernetes — Helm deployments with probes, PVCs and resource limits; NGINX Ingress
- Local LLM — MLX inference on Apple Silicon with a custom routing proxy (tested, on-demand model loading)
  and router-side long-term memory (MemPalace)
- Ops automation — scheduled health checks and patching with backup, tests and automatic rollback

---

## Author

Yavuz — Cloud Platform Engineer
