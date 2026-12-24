# Sourced by ai-start.sh, start.sh and update-openwebui.sh: the cluster of this checkout (scripts/settings.py), whatever
# kubectl context is active. Exits before the caller changes anything if environment.json is broken.
#   "${KUBECTL[@]}" get pods          an array, not a function: it also works behind timeout and sudo
#   "${SUDO_KUBECTL[@]}" …            as root, still with this user's kubeconfig
#   $WEBUI_URL                        Open WebUI of this checkout
_settings="$(dirname "${BASH_SOURCE[0]}")/settings.py"
_kubectl_args="$(python3 "$_settings" kubectl)" && WEBUI_PORT="$(python3 "$_settings" webui-port)" &&
  [ -n "$_kubectl_args" ] && [ -n "$WEBUI_PORT" ] ||
  { echo "✗ No usable cluster settings for this checkout (environment.json) — nothing changed" >&2; exit 1; }
KUBECTL=(kubectl)
while IFS= read -r _arg; do KUBECTL+=("$_arg"); done <<< "$_kubectl_args"
SUDO_KUBECTL=(sudo env "KUBECONFIG=${KUBECONFIG:-$HOME/.kube/config}" "${KUBECTL[@]}")
WEBUI_URL="http://localhost:$WEBUI_PORT"
