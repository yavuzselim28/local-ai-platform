# Third-party software and models

What this platform installs, starts or downloads, and under which license. None of it is part of this repository:
it is fetched from its own source during the setup, unmodified. The [LICENSE](../LICENSE) of this repository covers
only the original code and documentation here.

Read from the projects themselves (license file, package metadata or model card) on 2026-12-25. The linked source
decides, not this list. `scripts/test_third_party.py` fails if an image, model, package or tool used here is missing.

## Services in the cluster

| Name | Used for | License |
|---|---|---|
| `ghcr.io/open-webui/open-webui` | chat interface | [Open WebUI License](https://github.com/open-webui/open-webui/blob/main/LICENSE), see below |
| `docker.io/searxng/searxng` | web search | [AGPL-3.0](https://github.com/searxng/searxng/blob/master/LICENSE) |
| `quay.io/argoproj/argocd` | deployment from Git | [Apache-2.0](https://github.com/argoproj/argo-cd/blob/master/LICENSE) |
| `viaductoss/ksops` | decrypts secrets for ArgoCD | [Apache-2.0](https://github.com/viaduct-ai/kustomize-sops/blob/master/LICENSE) |
| `envoy-gateway` | gateway for chat.local and argocd.local, with the CRDs of the [Gateway API](https://github.com/kubernetes-sigs/gateway-api/blob/main/LICENSE) (Apache-2.0) | [Apache-2.0](https://github.com/envoyproxy/gateway/blob/main/LICENSE) |
| `quay.io/prometheus/prometheus` | collects the numbers of the monitoring | [Apache-2.0](https://github.com/prometheus/prometheus/blob/main/LICENSE) |
| `docker.io/grafana/grafana` | shows them | [AGPL-3.0](https://github.com/grafana/grafana/blob/main/LICENSE), unmodified |
| `registry.k8s.io/kube-state-metrics/kube-state-metrics` | state of the cluster as numbers | [Apache-2.0](https://github.com/kubernetes/kube-state-metrics/blob/main/LICENSE) |
| `docker.io/envoyproxy/envoy` | the proxy it starts | [Apache-2.0](https://github.com/envoyproxy/envoy/blob/main/LICENSE) |

## Models

| Name | Used for | License |
|---|---|---|
| `mlx-community/Qwen3.8-27B-4bit` | daily model, images | [Apache-2.0](https://huggingface.co/mlx-community/Qwen3.8-27B-4bit), from [Qwen/Qwen3.8-27B](https://huggingface.co/Qwen/Qwen3.8-27B) |
| `mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit` | code | [Apache-2.0](https://huggingface.co/Qwen/Qwen3-Coder-30B-A3B-Instruct/blob/main/LICENSE) |
| `onnx-community/embeddinggemma-300m-ONNX` | search in the memory (MemPalace) | [Gemma Terms of Use](https://ai.google.dev/gemma/terms), see below |

## Programs on the Mac

| Name | Used for | License |
|---|---|---|
| `mlx-lm` | runs the text models | [MIT](https://github.com/ml-explore/mlx-lm/blob/main/LICENSE) |
| `mlx-vlm` | runs the image model | [MIT](https://github.com/Blaizzy/mlx-vlm/blob/main/LICENSE) |
| `mempalace` | memory | [MIT](https://github.com/MemPalace/mempalace/blob/main/LICENSE) |
| `docker` | Docker Desktop with Kubernetes | [Docker Subscription Service Agreement](https://www.docker.com/legal/docker-subscription-service-agreement/), see below |
| `visual-studio-code` | editor, optional | [Microsoft license terms](https://code.visualstudio.com/license) |
| `terraform` | optional, not needed by the platform | [BUSL-1.1](https://github.com/hashicorp/terraform/blob/main/LICENSE) since version 1.6 |
| `kubectl`, `helm`, `kind` | cluster tools | Apache-2.0 |
| `awscli`, `k9s`, `kubectx`, `stern` | optional tools | Apache-2.0 |
| `sops` | encrypts the secrets | [MPL-2.0](https://github.com/getsops/sops/blob/main/LICENSE) |
| `gnupg` | keys for sops | GPL-3.0-or-later |
| `gh`, `pipx`, `ruff` | GitHub access, Python programs, code check | MIT |
| `git`, `watch` | version control, terminal tool | GPL-2.0-or-later and others |
| `tailscale` | access from the phone, optional | [BSD-3-Clause](https://github.com/tailscale/tailscale/blob/main/LICENSE) |
| `vllm-swift` | other server for the daily model, optional | [Apache-2.0](https://github.com/TheTom/vllm-swift/blob/main/LICENSE) |
| `python` | all scripts, standard library only | Python-2.0 (PSF) |

## Terms worth knowing

- **Open WebUI:** its name and logo must stay visible. Exceptions named in the license: at most 50 users within 30 days,
  or a permission from the copyright holder. This setup does not change them.
- **EmbeddingGemma:** the Gemma terms include a list of prohibited uses and must be passed on together with the model.
- **SearXNG:** whoever changes it and lets others use it over a network has to offer them the changed source. It runs
  unmodified here, only its settings are ours.
- **Docker Desktop:** larger organizations need a paid subscription; the agreement names the limits.
