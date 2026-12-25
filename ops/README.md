# Ops Agents

A small "ops team" that takes care of patches and the health of the local setup. Fixed, tested procedures do the
work; the local LLM only summarizes and assesses release notes (where a mistake is harmless or caught by a rollback).

```
              ┌──────────────────────┐
  launchd ──► │ Coordinator (ops.py) │  daily 9:30
              └──────────┬───────────┘
     ┌──────────────┬────┴─────────┬──────────────┐
     ▼              ▼              ▼              ▼
 🩺 Health      🔧 Patch       📰 Scout       📋 Reporter
 checks state   updates with   reads release  report + macOS
 + updates      backup/test/   notes (LLM or  notification
                rollback       keywords)      (LLM summary)
```

| Agent | File | Job |
|---|---|---|
| Health | `agents/health.py` | Docker/K8s, pods (container status + restarts since the last run), disk/swap/RAM, AI stack incl. a real 1-token request to the Daily model and memory (MemPalace), ArgoCD sync, repo, available updates. Changes nothing. |
| Patch | `agents/patch.py` (order), `agents/patch_*.py` (one per component) | One daily run updates everything: Homebrew, Docker Desktop (its own updater, no sudo — Docker/Kubernetes are awaited afterwards), Open WebUI via GitOps (DB backup → commit + push of `charts/open-webui/values.yaml` → ArgoCD rolls out → version check → on failure `git revert` + push; skipped if Kubernetes isn't up), mlx-lm (only while the AI stack is off; test stack + `test_gateway.py --live`, otherwise back), MemPalace (backup on every run with the service briefly stopped; update → check service/integrity/search, otherwise roll back version **and** data), ArgoCD/Envoy Gateway: patches always, **minor/major versions automatically if the scout gives the green light**, otherwise queued for `ai ops approve` (rollback to the old version on failure). Every change → `ops/state/changes.jsonl`. Agent commits: `chore: … (Ops-Agent)`. |
| Scout | `agents/scout.py` | Release notes between installed and newest (for jumps: the `.0` release of every minor version + patches of the target version) → security update? Breaking changes? **Does it affect this setup?** (matched against the objects of the Gateway API, ConfigMaps and K8s version in use). Daily model, otherwise keyword search; only model assessments are cached. |
| Recovery | `agents/recovery.py` | Backs up Open WebUI every day, also without an update. Once a week, or with `ai ops recovery`, it starts Open WebUI (container without network) and MemPalace (read-only, own port) with **copies** of their newest backups: do they start, are accounts and chats there, does the search answer? Never touches the running system. |
| Scan | `agents/scan.py` | Once a week, or with `ai ops scan`: known vulnerabilities in the images of the cluster and in the AI programs, found by [grype](https://github.com/anchore/grype) (`brew install grype`). Warns only if one is being exploited (CISA KEV) or likely to be (EPSS from 10 %), the rest is only counted. What was checked and does not apply here is in `ops/grype/` with its reason, only for that image or program, bound to the package version. |
| Evaluation | `agents/evaluation.py` | `ai eval`: 30 fixed tasks, speed and memory of the local models; also before and after an mlx-lm update. Advice only, see [below](#do-the-models-still-answer-as-well). |
| Reporter | `agents/reporter.py` | Markdown report `ops/reports/latest.md` + macOS notification; LLM summary only if Daily is already running |

## Usage
```bash
python3 ops/ops.py status                     # overview (ai ops)
python3 ops/ops.py report                     # ai ops report: changes since you last looked + latest report
python3 ops/ops.py report --changes           # change history (--days N)
python3 ops/ops.py approve                    # review queued major updates, approve with y/n (--yes: all)
python3 ops/ops.py health                     # check state + updates
python3 ops/ops.py patch                     # what runs automatically every day
python3 ops/ops.py patch --dry-run           # show what the run would do
python3 ops/ops.py recovery                  # start copies of the newest backups (ai ops recovery)
python3 ops/ops.py scan                      # known vulnerabilities (ai ops scan)
python3 ops/ops.py versions                  # installed versions vs. versions.json (--write: record them)
python3 ops/ops.py rotate                    # rotate the gateway key now, no downtime (--dry-run: check only)
python3 ops/ops.py admin-key                 # store the Open WebUI admin key from the clipboard (keychain)
python3 -m unittest discover -s ops          # tests
./ops/install-launchd.sh                      # install the schedule (--remove to uninstall)
```
Options: `--no-ai` (no model), `--quiet` (no notification). Exit code 0 ok, 1 warning, 2 error, 3 crashed (a crash
report is still written as `latest.md` + notification). Command output and reports are in English, or in German after
`ai config lang de`.

## Update channels
`ai config updates latest` (default): the daily run installs the newest upstream versions, as described above.

`ai config updates release`: reproducible releases. The run follows the newest tag `vX.Y.Z` of this repo and installs the
versions from its `versions.json` (`agents/release.py`): DB backup → all ArgoCD applications on the tag → health and
version check → ArgoCD, Envoy Gateway, mlx-lm, MemPalace → check out the tag. If a step fails, the applications go back to
the commit they ran on before and scheduled runs skip that release. Tags that were moved after being fetched are refused.
Preview: `AI_UPDATES=release ai ops patch --dry-run`. Back to normal: `ai config updates latest`, `git checkout main`,
`argocd/bootstrap.sh`.

Making a release requires [local quality approval](../docs/runbooks/quality.md). Run `ai ops versions --write`,
commit, push the branch, then run `ai quality --release`. Tag the approved commit and push that tag.
The release agent compares the remote tag with the local commit and refuses missing or failed approvals.

Limits: Homebrew and Docker Desktop are not updated in this channel (no fixed versions), mlx-vlm is only compared by
`ai ops versions`, mlx-lm waits until the AI stack is off, and the gateway key is not rotated (it comes from the release).
If a release brings another Open WebUI version and fails, its database is restored from the backup taken right before:
what was written in between is lost, the replaced file stays on the volume as `webui.db.failed`.

## Safety rules of updates and rollbacks
- **Backup**: only an intact file with the core tables of Open WebUI counts. It is checked before the cluster is touched and
  again (checksum) on the volume before the swap.
- **Restore**: only once ArgoCD is confirmed to be on the old commit and Open WebUI on the old version, otherwise the new one
  could migrate the restored file again. Not confirmed → the database is left alone, the report names the backup and shows the
  rollback as failed. If the new version provably never started (same rollout number, or its image could not
  be pulled and never was there, with events that reach back to its first pod), nothing is restored. If that cannot be told, a human decides: a restore would delete the chats since the backup.
- **One restore at a time**: its pause of ArgoCD is also the lock, written only if the application is unchanged since it was
  read. A second restore, also from another checkout, is refused and changes nothing.
- **Swap**: the live file is copied to `webui.db.failed` (with its `-wal`) and replaced in one step at the very end. If the
  database is still in use or any step before fails, it stays as it is. An earlier `webui.db.failed` goes only once the new
  copy is complete. If the live database ends up without its log, Open WebUI stays stopped and ArgoCD paused.
- **Release**: ArgoCD follows the approved commit, not the tag, so a tag moved after the check changes nothing, neither the
  versions nor the decision about a restore. It starts only if all applications are healthy on one common commit: that commit
  is the way back, never a tag.
- **Unknown outcome**: if nobody can tell whether the database file was exchanged (timeout, lost connection, interrupted run),
  Open WebUI stays stopped, ArgoCD paused and the helper pod in place. The report says so. Check the files `webui.db*` on the
  volume first: `.failed` is the replaced database, `.restore` the backup that was not put in place yet. Then remove the
  helper pod, scale to 1, remove the annotation `local-ai-platform/stopped-by` of the deployment and the
  annotations `skip-reconcile` and `paused-by` of the application. Until then every further restore refuses to start.
- **Test against a real Kubernetes**: `python3 ops/cluster_test.py` runs the restore with made-up data in a kind cluster of its
  own (`test`, about 2 minutes). It only runs during the test and has its own kubeconfig. Run it after changes to `webui_db.py`.
- **Clean-up**: a restore takes back only its own changes (ArgoCD pause, scaling, helper pod) and leaves alone what
  somebody else changed meanwhile. What could not be taken back is
  in the report, e.g. "ArgoCD still paused". Our own pause carries the annotation `local-ai-platform/paused-by`.
- **Git**: agents and `update-openwebui.sh` commit and push only from `main`, with nothing staged, no changes in the file
  itself and **no unpushed commits**; otherwise the update waits and the report says why. After the push the remote is asked
  whether the commit is really there. A failed push is undone locally, unless
  the checkout was changed meanwhile or GitHub gives no clear answer: then the local commit stays and the report says so. A key
  rotation keeps both keys in that case, and also until every user of the old key is confirmed to be back on it.
- **MemPalace**: no backup, update or rollback while its service is not confirmed to be stopped; its data goes back only
  once the old version is confirmed to be installed again and the archive is completely unpacked. Otherwise the service stays
  stopped and the palace as it is.

## Several clusters
A checkout manages exactly one cluster: `dev` (context `docker-desktop`) with Open WebUI on port 3000, or the one named in its
`environment.json` (not in git; fields in `scripts/settings.py`). The agents, `argocd/bootstrap.sh`, `scripts/sops-setup.sh`
and the scripts that source `scripts/cluster.sh` (`ai start`, `chat-local`, `update-openwebui`) always pass that cluster to kubectl, whatever context is active; a broken file stops them. With
`"host": false` the run leaves Homebrew, Docker Desktop, mlx-lm and MemPalace alone, because they belong to the Mac, not
to the cluster. Browser addresses: http://dev.localhost:3000 and
http://prod.localhost:3001 (`*.localhost` always is this Mac; separate names keep the logins apart). So a second cluster can
follow releases (`"updates": "release"`) next to the everyday one on `latest`.

Each checkout has its own daily run (`ops/install-launchd.sh` there): `ops-daily` at 9:30, the others `ops-daily-<name>` at
10:30 (`"daily_at"`). Runs that change something never overlap: a scheduled one waits up to 2 h for the other, because an
update of Docker Desktop restarts every cluster. `ai ops status` lists all of them.

## Missed runs
launchd starts the run on schedule (daily 9:30) **and at every login**, each with `--auto`: a run only happens if none has
happened since the most recent scheduled time (read from the plist), counting runs up to 1 h before it. This catches
up runs missed because the Mac was **switched off** (launchd only catches up schedules missed during *sleep*) —
without double runs (login 9:00 → run; schedule 9:30 → skipped). A late catch-up (22:00) does not skip the next
morning. After login a run waits up to 5 min for the cluster. `ai start` does not need to be running.

If a run does not happen or keeps crashing, `ops-watch` (`ops/watch.py`, every 30 min) sends a notification after about
2 h, repeated once per day. Only time the Mac is awake counts, so a Mac that was off raises no alarm. The health check in
turn reports if `ops-watch` is missing or fails. A broken schedule file is reported once per day, the others stay watched. All of this stays on the Mac: while it is off, nobody is told.

## Major updates: automatic, a human only when needed
The patch agent applies minor/major versions of ArgoCD and Envoy Gateway **automatically** if the Daily
model has read the release notes and no change affects **this setup** (if the model isn't running it is started
briefly). Otherwise — or if an automatic attempt had to be rolled back — the update is queued: a note in the report,
notification, `ai ops status` and `ai ops report`; `ai ops approve` shows the reasoning and asks y/n. Approved updates also run
with rollback to the old version.

Traceability: every applied, rolled back or failed change is recorded with its trigger (automatic / approved) and the
scout's assessment in `ops/state/changes.jsonl` → `ai ops report --changes`.

Limits of the rollback: manifests are reapplied, but CRD changes and newly added objects remain; the check afterwards
detects "not running", not subtly changed behaviour. Open WebUI rolls back via `git revert`, including its
database (`agents/webui_db.py`).

## Do the models still answer as well?
`ai eval` asks the local models 30 fixed, invented tasks (about 2½ minutes): questions with one right answer, programs that are
run against tests, one picture. Programs of the model run in a sandbox that can only read Python itself, with limited time, memory
and output. Every programming task has a sample solution that must pass its own tests (`ops/test_evaluation.py`).

- The result is compared with the last one, `ai eval --last` shows it again. The mlx-lm update does the same before and after.
- It **only advises**: no update is rolled back and no release is blocked because of it.
- A warning needs two more unsolved than newly solved tasks, 25 % less speed or 20 % more memory.
- Measured noise (2026-12-25, four unchanged runs): the same 28 of 30 tasks every time. Daily 17.5 tokens/s both times, Coder 91.8
  and 91.0, the same memory. With test suites running at the same time the Coder lost 15 %. With a temperature of 1.6 instead of
  0, 10 of the first 13 tasks failed. Smaller losses than that have not been measured.
- Do not chat and do not run anything heavy meanwhile: both change the speed.

## Deliberately NOT automatic
- Deleting a backup that failed its trial, or restoring one: a person decides
- macOS updates, Kubernetes itself (it comes with Docker Desktop)
- mlx-lm while the AI stack is running (updated on the next run)

## Tested
2026-12-03: GitOps takeover (ArgoCD in sync, no pod restart); commit/push/revert path with tests against a throwaway
repo; ingress-nginx 1.12.8 → 1.15.1 via `ai ops approve`.

2026-12-02: update **and** rollback for Open WebUI, mlx-lm and ingress-nginx (ArgoCD uses the same path); real run
ArgoCD 3.3.8 → 3.3.19, ingress-nginx 1.12.0 → 1.12.8; run under launchd.

Logs: `~/Library/Logs/ops-daily*.log`, `ops-watch.log`. Backups: `~/Backups/webui-*.db`,
`~/Backups/mempalace-*.tar.gz` (last 14 each, and the last one proven to work; files with a name added by hand, `webui-…-before-x.db`, are never deleted). State: `ops/state/` (restart counters, scout cache, approvals
`pending.json`, change log `changes.jsonl`, lock). Reports and state are not in git.
