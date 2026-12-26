#!/usr/bin/env bash
# Run in the snapshot selected by the pre-push hook, or directly in CI.
set -euo pipefail
python_bin="$(command -v python3.13 || command -v python3)"
for t in scripts/test_*.py; do
  case $t in scripts/test_gateway_*) continue ;; esac      # started by test_gateway.py
  echo "== $t"; "$python_bin" "$t"
done      # by name, so a new file cannot be forgotten
(cd ops && "$python_bin" -m unittest discover -p 'test_*.py')
bash scripts/quality-ruff.sh check --no-cache ops scripts
helm lint charts/open-webui
helm lint charts/gateway
helm lint charts/monitoring
helm lint argocd/apps --set repoURL=https://example.org/repo.git
git ls-files -z '*.sh' 'scripts/git-hooks/*' | while IFS= read -r -d '' file; do bash -n "$file"; done
