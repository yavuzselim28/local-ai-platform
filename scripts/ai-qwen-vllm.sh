#!/usr/bin/env bash
# ai models vllm — alternative to ai start: Qwen3.8-27B on vllm-swift with the TurboQuant KV cache (port 8000).
# First ends a running vllm-swift server on port 8000; a foreign program there is only reported.
# Do not run it together with ai start (RAM).
# Open WebUI: the connection :8000 is off by default (Admin Settings → Connections).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free_ports.py" vllm || exit 1
exec vllm-swift serve mlx-community/Qwen3.8-27B-4bit --served-model-name qwen3.8-27b --max-model-len 40960 \
  --enable-auto-tool-choice --tool-call-parser hermes --additional-config '{"kv_scheme": "turbo4v2", "kv_bits": 4}'
