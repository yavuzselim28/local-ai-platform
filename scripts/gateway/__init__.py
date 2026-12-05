"""AI gateway: one OpenAI-compatible endpoint in front of the local models: routing, request policies,
guardrails, scheduling, on-demand model lifecycle, memory and OCR.

Modules:
  config    — the ONE place for models, ports, sampling, start parameters, paths
  routing   — routing rules (daily vs. coder vs. vision), pure functions
  policies  — rewrite a request before forwarding (sampling, tools, language hint, triage), pure functions
  guard     — loop detection and clean stream termination
  coder     — start/unload on-demand models (process management)
  stats     — statistics file (JSONL) with rotation
  upstream  — reachability of the model servers
  memory    — memory via MemPalace: recall memories, file chats
  ocr       — text recognition for Open WebUI (scanned PDFs, images) via the vision model
  priority  — chats take priority over background tasks
  watchdog  — restart a hung Daily server
  server    — HTTP gateway server (orchestration only)
"""
