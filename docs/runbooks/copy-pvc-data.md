# Copy Data Between PVCs

## Problem
When a Helm release name changes, a new empty PVC is created.
The old PVC still contains the data (e.g. app data) but the new Pod uses the new empty PVC.

## When do I need this?
- After renaming a Helm release
- After migrating from manual `helm install` to ArgoCD
- When moving data from one PVC to another

## Solution
Stop everything that uses the two PVCs, back up the destination, then copy with a temporary Pod.

**Not for the Open WebUI database after a failed update:** the agents restore it themselves (`ops/agents/webui_db.py`).

## Steps

### 1. Check which PVCs exist
```bash
kubectl get pvc -n <namespace>
```

### 2. Stop both consumers
`ReadWriteOnce` does **not** protect the data: it allows several Pods on the same node, and there is only one node here. A
SQLite database that is overwritten while an app writes to it is damaged. ArgoCD would undo the scaling, so pause it first:
```bash
kubectl annotate application <app> -n argocd argocd.argoproj.io/skip-reconcile=true
kubectl scale deployment <deployment-name> -n <namespace> --replicas=0      # for both the old and the new consumer
kubectl get pods -n <namespace>                                            # continue only when their Pods are gone
```

### 3. Create the copy Pod
It works in `/new/.pvc-copy`: a checked copy of the source first, then the present content of the destination goes to
`.pvc-copy/before` and the copy takes its place. It notes how far it got: **after an interruption delete the Pod and create it
again, it goes on where it stopped.** Nothing of the old data is deleted.
```bash
cat > /tmp/copy-pod.yaml << 'YAML'
apiVersion: v1
kind: Pod
metadata:
  name: pvc-copy
  namespace: <namespace>
spec:
  containers:
    - name: copy
      image: <image-already-in-cluster-with-python3>     # e.g. the one of Open WebUI
      command:
        - sh
        - -ec
        - |
          cd /new
          w=.pvc-copy                                # everything this script needs is in here
          mkdir -p $w
          [ -e $w/by-runbook ] || [ -z "$(ls -A $w)" ] || { echo "$w holds something else, nothing changed"; exit 1; }
          touch $w/by-runbook
          if [ ! -e $w/copied ]; then                # 1. a complete, checked copy next to the present data
            rm -rf $w/new
            mkdir $w/new
            cp -a /old/. $w/new/
            find $w/new -name '*.db' -o -name '*.sqlite3' | while read -r f; do
              python3 -c 'import sqlite3, sys; r = sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0]; sys.exit(r != "ok")' "$f"
            done
            mkdir -p $w/before
            sync
            touch $w/copied
          fi
          if [ ! -e $w/moved ]; then                 # 2. the present data goes to .pvc-copy/before
            for f in * .[!.]*; do
              [ "$f" = $w ] || [ ! -e "$f" ] || mv "$f" $w/before/
            done
            sync
            touch $w/moved
          fi
          for f in $w/new/* $w/new/.[!.]*; do [ ! -e "$f" ] || mv "$f" .; done      # 3. the copy takes its place
          sync
          echo DONE
      volumeMounts:
        - name: old-storage
          mountPath: /old
          readOnly: true
        - name: new-storage
          mountPath: /new
  volumes:
    - name: old-storage
      persistentVolumeClaim:
        claimName: <source-pvc-name>
    - name: new-storage
      persistentVolumeClaim:
        claimName: <destination-pvc-name>
  restartPolicy: Never
YAML

kubectl apply -f /tmp/copy-pod.yaml
```

### 4. Watch the logs
```bash
kubectl logs -n <namespace> pvc-copy -f
```
Wait for `DONE` at the end. Without it the destination may be half exchanged: do not start any consumer, create the Pod again.

### 5. Cleanup
```bash
kubectl delete pod pvc-copy -n <namespace>
```

### 6. Start again
```bash
kubectl scale deployment <deployment-name> -n <namespace> --replicas=1
kubectl annotate application <app> -n argocd argocd.argoproj.io/skip-reconcile-
```
Once the app works with the copied data, delete `.pvc-copy` on the volume: it still holds the old data, and with it there
another copy would not start from the beginning.

## Command Explanation

| Command | Meaning |
|---------|---------|
| `cp` | Copy |
| `-a` | Archive mode — preserves permissions, timestamps, and copies recursively |
| `/old/.` | Everything inside /old including hidden files |
| `sh -ec`, `echo DONE` | Stop at the first error; DONE appears only if every step was successful |
| `restartPolicy: Never` | Pod runs once and stops, does not restart |

## Notes
- The destination needs free space for a second copy of the data
- Use an image that is already in the cluster if there is no internet access
