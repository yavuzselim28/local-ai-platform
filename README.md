# Local Kubernetes Platform

> Multi-tenant platform engineering lab built on Docker Desktop (Kubernetes) on a MacBook Pro M5 Pro (64GB RAM).
> Mirrors a production ROSA (Red Hat OpenShift on AWS) setup for hands-on platform engineering practice.

---

## Architecture

```
Cluster (docker-desktop)
├── phoenix-dev      → Tenant "Phoenix" (Development)
├── phoenix-prod     → Tenant "Phoenix" (Production)
├── atlas-dev        → Tenant "Atlas" (Development)
├── atlas-prod       → Tenant "Atlas" (Production)
├── monitoring       → Prometheus + Grafana + OpenCost
├── ingress-nginx    → NGINX Ingress Controller
├── cert-manager     → Automatic TLS certificate management
└── phoenix          → Open WebUI (+ Ollama) — talks to local MLX models on the host
```

**Reachable Services:**

| URL | Service |
|-----|---------|
| http://localhost:3000 | Open WebUI (port-forward, started by `ai-start`) |
| https://ollama.local | Open WebUI via Ingress (`ollama-start`) |
| http://grafana.local | Grafana Dashboard |
| http://opencost.local | OpenCost Chargeback |
| https://argocd.local | ArgoCD GitOps Dashboard |

---

## Stack

| Tool | Purpose |
|------|---------|
| Docker Desktop | Local Kubernetes cluster |
| Helm | Package management (Prometheus, OpenCost, NGINX, Ollama) |
| ArgoCD | GitOps continuous deployment |
| cert-manager | Automatic TLS certificate lifecycle management |
| mkcert | Local CA for trusted HTTPS without browser warnings |
| Prometheus + Grafana | Monitoring and observability |
| OpenCost | Chargeback and cost allocation per tenant |
| NGINX Ingress | Ingress controller with local DNS via /etc/hosts |
| MLX (mlx_lm.server, vllm-swift) | Local LLM inference on Apple Silicon (Qwen3.8-27B + Qwen3-Coder-30B) |
| Open WebUI | Chat UI in the cluster, connected to the host MLX servers |

---

## Repository Structure

```
mac-setup/
├── charts/
│   └── ollama/              # Custom Helm Chart: Ollama + Open WebUI
│       ├── Chart.yaml
│       ├── values.yaml
│       └── templates/
│           ├── deployment.yaml   # Deployments with Readiness + Liveness Probes
│           ├── service.yaml
│           ├── ingress.yaml      # TLS Ingress with cert-manager annotation
│           └── pvc.yaml          # Persistent storage for Ollama and Open WebUI
├── docs/
│   └── runbooks/
│       ├── copy-pvc-data.md      # How to copy data between PVCs
│       └── tls-cert-manager.md   # TLS setup with cert-manager and mkcert
├── scripts/
│   ├── ai-start.sh          # One command: Docker/K8s, loopback, Open WebUI port-forward, both models
│   ├── ai-qwen.sh           # Qwen3.8-27B (daily, :8081) + Qwen3-Coder-30B (coder, :8082) on mlx_lm.server + router (:8083)
│   ├── qwen/                # Router package: one responsibility per module
│   │   ├── config.py        #   single source of truth: models, ports, sampling, server commands
│   │   ├── routing.py       #   daily vs. coder rules (pure functions)
│   │   ├── policies.py      #   request rewriting before forwarding (pure function)
│   │   ├── guard.py         #   loop detection + clean stream termination
│   │   ├── coder.py         #   start coder on demand, unload when idle
│   │   ├── stats.py         #   JSONL request statistics with rotation
│   │   ├── upstream.py      #   model server health checks
│   │   └── server.py        #   HTTP router (orchestration only)
│   ├── qwen_router.py       # Entry point for the router (qwen-auto / qwen-daily / qwen-coder)
│   ├── test_router.py       # Tests for routing rules and router (--live against the running stack)
│   ├── ai_stats.py          # Request statistics from the router (duration, loop guard, coder load times)
│   ├── chat.py              # Terminal chat with automatic daily/coder routing
│   ├── port-forward.sh      # Open WebUI → localhost:3000 (LaunchAgent)
│   ├── start.sh             # Cluster pods + ingress port-forward (ollama-start)
│   └── update-openwebui.sh  # Update Open WebUI image
├── ops/                     # Ops agents: health, patch (backup/test/rollback), release scout, reporter + launchd
├── kagent/                  # kagent manifests (currently not installed)
├── setup-mac.sh             # Full Mac bootstrap script
├── ingress.yaml             # Ingress resources (grafana, opencost)
├── rbac.yaml                # RBAC roles and bindings per tenant
├── quotas.yaml              # ResourceQuotas per namespace
├── limitrange.yaml          # LimitRange per namespace
├── networkpolicy.yaml       # NetworkPolicy for Phoenix tenants
├── networkpolicy-atlas.yaml # NetworkPolicy for Atlas tenants
├── platform-doku.md         # Full platform documentation (German)
├── SYSTEM_CONTEXT.md        # Current state of the whole local setup (German)
├── MLX_CONTEXT.md           # MLX inference stack details (German)
└── openshift-local-setup.md # CRC / OpenShift Local setup notes
```

---

## GitOps with ArgoCD

This repository is the GitOps source of truth. ArgoCD watches the `charts/ollama` path and automatically syncs changes to the cluster.

```
Git Push → ArgoCD detects change → Auto-sync to Kubernetes
```

### Deploy Ollama via ArgoCD

```bash
argocd app create ollama-app \
  --repo https://github.com/yavuzselim28/mac-setup \
  --path charts/ollama \
  --dest-server https://kubernetes.default.svc \
  --dest-namespace ollama \
  --sync-policy automated
```

```bash
argocd app get ollama-app
```

---

## Getting Started

### Prerequisites

```bash
brew install kubectl helm argocd k9s mkcert
```

### 1. Bootstrap Mac environment

```bash
chmod +x setup-mac.sh && ./setup-mac.sh
```

### 2. Tenant namespaces and policies

```bash
kubectl create namespace phoenix-dev
kubectl create namespace phoenix-prod
kubectl create namespace atlas-dev
kubectl create namespace atlas-prod

kubectl label namespace phoenix-dev tenant=phoenix
kubectl label namespace phoenix-prod tenant=phoenix
kubectl label namespace atlas-dev tenant=atlas
kubectl label namespace atlas-prod tenant=atlas

kubectl apply -f quotas.yaml
kubectl apply -f limitrange.yaml
kubectl apply -f rbac.yaml
kubectl apply -f networkpolicy.yaml
kubectl apply -f networkpolicy-atlas.yaml
```

### 3. Monitoring (Prometheus + Grafana)

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
kubectl create namespace monitoring

helm install monitoring prometheus-community/kube-prometheus-stack -n monitoring \
  --set "prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.accessModes[0]=ReadWriteOnce" \
  --set "prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage=10Gi" \
  --set "grafana.persistence.enabled=true" \
  --set "grafana.persistence.size=2Gi"
```

### 4. Chargeback (OpenCost)

```bash
helm repo add opencost https://opencost.github.io/opencost-helm-chart
helm repo update

helm install opencost opencost/opencost -n monitoring \
  --set opencost.exporter.defaultClusterId=local \
  --set opencost.prometheus.internal.enabled=true \
  --set opencost.prometheus.internal.serviceName=monitoring-kube-prometheus-prometheus \
  --set opencost.prometheus.internal.namespaceName=monitoring \
  --set opencost.prometheus.internal.port=9090
```

### 5. Ingress and local DNS

```bash
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
helm install ingress-nginx ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace

sudo sh -c 'echo "127.0.0.1 grafana.local opencost.local ollama.local argocd.local" >> /etc/hosts'

kubectl apply -f ingress.yaml
```

### 6. TLS with cert-manager and mkcert

```bash
# Install mkcert CA
mkcert -install

# Install cert-manager
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.17.1/cert-manager.yaml

# Load mkcert CA into cert-manager
kubectl create secret tls mkcert-ca \
  --cert="$HOME/Library/Application Support/mkcert/rootCA.pem" \
  --key="$HOME/Library/Application Support/mkcert/rootCA-key.pem" \
  -n cert-manager

# Create ClusterIssuer
kubectl apply -f - <<EOF
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: mkcert-issuer
spec:
  ca:
    secretName: mkcert-ca
EOF
```

See `docs/runbooks/tls-cert-manager.md` for full details.

### 7. Ollama and Open WebUI

```bash
helm upgrade --install ollama-app ~/ollama-k8s/ollama-chart -n phoenix -f charts/ollama/values.yaml
```

> No ArgoCD Applications are configured at the moment — deploys go through Helm directly.
> Open WebUI stores its model connections in its database; change them under Admin Settings → Connections.

### 8. Local models

```bash
ai-start     # everything: cluster, port-forward, both Qwen models
ai-chat      # terminal chat (second tab)
```

---

## Persistent Storage

| Component | PVC | Size | Contents |
|-----------|-----|------|----------|
| Ollama | ollama-app-pvc | 10Gi | LLM models (Ollama scaled to 0 — models now run on the host via MLX) |
| Open WebUI | ollama-app-webui-pvc | 2Gi | Chats, settings, uploads |
| Prometheus | auto-generated | 10Gi | Metrics history |
| Grafana | auto-generated | 2Gi | Dashboard configs |

---

## Local LLM Stack (M5 Pro 64GB)

Models run natively on the host via MLX (Apple Silicon GPU, unified memory) — not inside the cluster.

| Role | Model | Port | Memory | Notes |
|------|-------|------|--------|-------|
| Daily | Qwen3.8-27B (MLX 4-bit) | 8081 | ~16GB | General questions, reasoning |
| Coder | Qwen3-Coder-30B-A3B (MLX 4-bit) | 8082 | ~17GB | Code; MoE → fast |
| Alternative | Qwen3.8-27B on vllm-swift | 8000 | ~16GB | TurboQuant KV cache, batching |

The router starts the coder on the first coding request and unloads it after 15 minutes idle,
so most of the time only the daily model (~17GB) is resident.

### Router (:8083)

Open WebUI talks to one OpenAI-compatible endpoint that offers three models:

| Model | Behaviour |
|-------|-----------|
| `qwen-auto` | Picks daily or coder per message |
| `qwen-daily` | Always Qwen3.8-27B |
| `qwen-coder` | Always Qwen3-Coder-30B |

Routing is a fast keyword/pattern score — no model call. Strong signals (code fences, stack traces,
file names, error names, language/tool names, "write a … function") send a message to the coder.
Inside a coding conversation one weak signal is enough to stay there. Short follow-ups ("make it
shorter", "jetzt mit Tests") stay with the previous model; a short standalone question goes back to daily.
The router also adds a loop guard for streaming answers and logs request statistics (`ai-stats`).
Tests: `ai-test` (add `--live` to test against the running stack).

---

## Ops Agents

A small "ops team" keeps the local setup patched and healthy. Fixed, tested procedures do the work;
the local LLM only summarizes. Scheduled via launchd (daily 9:30, weekly Sunday 10:00, and on login
to catch up runs missed while the Mac was off).

| Agent | Task |
|-------|------|
| Health | Docker/K8s, pod restarts, disk/swap/RAM, AI stack, repo state, available updates — read-only |
| Patch | Daily: Homebrew. Weekly: Docker Desktop, Open WebUI (DB backup → upgrade → check → `helm rollback`), mlx-lm (tested via test stack), ArgoCD/ingress-nginx patch releases with rollback |
| Scout | Reads release notes between installed and latest version: security fixes, breaking changes |
| Reporter | Markdown report + macOS notification |

```bash
ops-status                                   # overview
python3 ops/ops.py patch --weekly --dry-run  # what Sunday's run would do
./ops/install-launchd.sh                     # install schedules
```

Details: [ops/README.md](ops/README.md)

---

## Mapping: Local to ROSA (Production)

| Local | ROSA / Work |
|-------|-------------|
| docker-desktop cluster | ROSA cluster on AWS |
| Namespace phoenix-dev | Namespace kunde-a-dev |
| ResourceQuota | ResourceQuota |
| LimitRange | LimitRange |
| RBAC | RBAC + OpenShift Groups |
| NetworkPolicy | NetworkPolicy |
| Prometheus + PVC | Dedicated Prometheus instance |
| OpenCost (simulated costs) | OpenCost (real AWS costs) |
| NGINX Ingress | HAProxy / OpenShift Router |
| mkcert + cert-manager | cert-manager + Let's Encrypt |
| grafana.local | grafana.firma.de |

---

## Runbooks

| Runbook | Description |
|---------|-------------|
| [Copy PVC Data](docs/runbooks/copy-pvc-data.md) | How to migrate data between PersistentVolumeClaims |
| [TLS with cert-manager](docs/runbooks/tls-cert-manager.md) | Local HTTPS with mkcert CA and cert-manager |

---

## Skills Demonstrated

- Multi-tenant Kubernetes — Namespace isolation, RBAC, NetworkPolicy, ResourceQuota, LimitRange
- Helm — Custom Chart development with Probes, PVCs, Resource Limits
- GitOps — ArgoCD with automated sync policies
- Observability — Prometheus + Grafana with persistent storage
- FinOps / Chargeback — OpenCost for per-tenant cost allocation
- TLS — cert-manager with local CA (mkcert), production-ready for Let's Encrypt
- Local LLM — MLX inference on Apple Silicon with a custom routing proxy, Open WebUI deployed via Helm
- Ops automation — scheduled health checks and patching with backup, tests and automatic rollback
- Platform Engineering — Reproducible environment mirroring production ROSA setup

---

## Author

Yavuz — Cloud Platform Engineer
