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
  stream    — pass a model's answer on to the client, with loop guard and thinking budget
  forward   — one request to a model: triage, hung Daily, errors in the middle of an answer
  app       — the parts of a running gateway, put together from the settings
  server    — HTTP: check a request, let the parts above work on it, start and stop
"""
