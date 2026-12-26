# Monitoring

Prometheus collects numbers, Grafana shows them. Everything runs in the cluster and nothing leaves the Mac: no account,
no cloud, no costs.

```sh
ai grafana      # opens http://127.0.0.1:3002, Ctrl-C ends the connection
```

| Dashboard | Answers |
|---|---|
| Overview | Is everything all right, and if not, where do I look? |
| AI gateway and models | How much is asked, how fast do the answers come, what goes wrong? |
| Cluster and delivery | Resources, restarts, ArgoCD, network and the monitoring itself |

![Overview](images/monitoring.png)

## What is collected

| Program | Where the numbers come from |
|---|---|
| AI gateway and models | `GET /metrics` of the gateway on the Mac (`scripts/gateway/metrics.py`), only while `ai start` runs |
| Memory and swap of the Mac | the same: models, Docker and programs share this memory |
| Pods, CPU, memory, disk | kubelet (cAdvisor) and kube-state-metrics |
| ArgoCD, Envoy, CoreDNS | their own metrics |

Only numbers with fixed labels: no questions, no answers, no users, no headers. What the dashboards and rules do not use is
dropped before it is stored. Numbers per bar are close, not exact: Prometheus estimates between two looks 30 seconds apart. The history goes back 30 days or 2 GB, whichever comes first.

## Alerts

The rules are in `charts/monitoring/files/rules.yml`. They appear on the Overview and in the report of the daily run
(`ai ops status`). Nothing is sent anywhere.

## Switching it on and off

On in dev, off in other clusters, because each needs 0.4 to 0.8 GB of the memory all clusters share. To change that, put
`"monitoring": true` or `false` into `environment.json` (README of [ops](../ops/README.md), several clusters) and run
`argocd/bootstrap.sh` again, with the `--revision` the cluster follows. Switched off, the programs go and the volume with the history
stays; delete it with
`kubectl --context docker-desktop -n monitoring delete pvc prometheus` (dev; for another cluster its `--kubeconfig` and `--context` from
`environment.json`).

Broken monitoring does not take back an update: `ai ops patch` does not wait for it, the report only mentions it.

## Access

- Grafana and Prometheus have no address outside the cluster. `ai grafana` connects this Mac, on 127.0.0.1 only. Pods of the same cluster can
  read the numbers: a NetworkPolicy would prevent that, but with the network of kind and Docker Desktop (kindnet) pods with one lose DNS
  when it restarts.
- Whoever gets there may look and change nothing: there is no login and no admin. Dashboards come from git.
- Prometheus has a key of its own that opens `/metrics` of the gateway and nothing else, so it cannot use the models. On the Mac it is in
  `~/Library/Application Support/ai-gateway/metrics-key`, for the cluster in `secrets/metrics-key.enc.yaml`. Without it `/metrics`
  is closed and the AI panels stay empty. It travels without TLS, like the chats between Open WebUI and the gateway: from the Docker VM to
  this Mac, never over a network.

A new key, or the first one of a fork with its own keys in `.sops.yaml`:

```sh
scripts/metrics-key.sh
```

Then commit and push `secrets/metrics-key.enc.yaml`. Neither the gateway nor Prometheus needs a restart, and the old key stays valid until
`scripts/metrics-key.sh --drop-old`. That checks the cluster of this checkout first. If several clusters have monitoring, wait until all of
them are in sync. If the change was interrupted or thrown away in git, `scripts/metrics-key.sh --undo` keeps only the key the cluster has.

## Changing a dashboard

Edit the JSON in `charts/monitoring/files/dashboards/`.
To try out a query: `kubectl --context docker-desktop -n monitoring port-forward svc/prometheus 9090`, then http://127.0.0.1:9090.
`scripts/test_monitoring.py` checks that every panel has a title and a description and only asks for numbers that are collected.
New versions of the three programs appear in the daily report; they are updated by hand in `charts/monitoring/values.yaml`.
