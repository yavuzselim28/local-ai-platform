# Copy Data Between PVCs

## Problem
When a Helm release name changes, a new empty PVC is created.
The old PVC still contains the data (e.g. app data) but the new Pod uses the new empty PVC.

## When do I need this?
- After renaming a Helm release
- After migrating from manual `helm install` to ArgoCD
- When moving data from one PVC to another

## Solution
Stop everything that uses the two PVCs, then copy with a temporary Pod.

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
It copies only into an **empty** destination and changes nothing in the source. If the app already started once with the new
PVC, or a copy was interrupted, the destination is not empty: then create **another** new PVC, copy into that one and let the app use
it. Do not delete a PVC to make room: with the reclaim policy `Delete` its data is gone for good.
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
          present=$(ls -A /new)                      # fails if it cannot be read
          [ -z "$present" ] || { [ "$present" = lost+found ] && [ -d /new/lost+found ]; } ||
            { echo "destination is not empty, nothing changed"; exit 1; }
          cp -a /old/. /new/
          python3 - <<'PY'
          import os, sqlite3
          def stop(error): raise error
          for folder, _, names in os.walk("/new", onerror=stop):
              for name in names:
                  path = os.path.join(folder, name)
                  if name.endswith((".db", ".sqlite3")) and not os.path.islink(path):
                      result = sqlite3.connect(path).execute("pragma integrity_check").fetchone()[0]
                      if result != "ok": raise SystemExit(f"{name}: {result}")
          PY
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
Wait for `DONE` at the end. Without it the copy is not complete: do not start any consumer, delete the Pod (step 5) and begin again with step 3.

### 5. Cleanup
```bash
kubectl delete pod pvc-copy -n <namespace>
```

### 6. Start again
```bash
kubectl scale deployment <deployment-name> -n <namespace> --replicas=1
kubectl annotate application <app> -n argocd argocd.argoproj.io/skip-reconcile-
```
Keep the source PVC until the app has worked with the copied data for a while.

## Command Explanation

| Command | Meaning |
|---------|---------|
| `cp` | Copy |
| `-a` | Archive mode — preserves permissions, timestamps, and copies recursively |
| `/old/.` | Everything inside /old including hidden files |
| `sh -ec`, `echo DONE` | Stop at the first error; DONE appears only if every step was successful |
| `restartPolicy: Never` | Pod runs once and stops, does not restart |

## Notes
- Use an image that is already in the cluster if there is no internet access
