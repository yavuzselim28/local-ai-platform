#!/usr/bin/env bash
# ai-qwen-vllm — Alternative zu ai-start: Qwen3.8-27B auf vllm-swift mit TurboQuant-KV-Cache (Port 8000).
# Beendet vorher einen laufenden vllm-swift-Server auf Port 8000; ein fremdes Programm dort wird nur gemeldet.
# Nicht zusammen mit ai-start laufen lassen (RAM).
# Open WebUI: Verbindung :8000 ist standardmäßig deaktiviert (Admin-Einstellungen → Verbindungen).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/free_ports.py" vllm || exit 1
exec vllm-swift serve mlx-community/Qwen3.8-27B-4bit --served-model-name qwen3.8-27b --max-model-len 40960 \
  --enable-auto-tool-choice --tool-call-parser hermes --additional-config '{"kv_scheme": "turbo4v2", "kv_bits": 4}'
