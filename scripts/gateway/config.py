"""Central configuration of the local Qwen stack — the ONLY place for models, ports and parameters.

Used by the gateway, ai chat, ai stats and (via CLI) by ai-qwen.sh:
  python3 scripts/gateway/config.py cmd daily    → start command for the Daily server
"""
from __future__ import annotations

import os
import time
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))     # also run as a script (ai-qwen.sh)
from i18n import tr  # noqa: E402


@dataclass(frozen=True)
class ModelConfig:
    name: str                    # "daily" | "coder" | "vision"
    hf_id: str                   # model in the HF cache (mlx-community/…)
    port: int
    max_tokens: int              # server default; Open WebUI sends no limit (mlx_lm's default 512 cuts answers off)
    server_sampling: dict = field(default_factory=dict)   # CLI defaults of mlx_lm.server
    request_sampling: dict = field(default_factory=dict)  # set by the gateway if the client sends nothing


DAILY = ModelConfig(
    name="daily", hf_id="mlx-community/Qwen3.8-27B-4bit", port=8081, max_tokens=16384,  # reasoning counts too
    server_sampling={"temp": 0.6, "top-p": 0.95, "top-k": 20},
    request_sampling={"temperature": 0.6, "top_p": 0.95, "top_k": 20},
)
CODER = ModelConfig(
    name="coder", hf_id="mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit", port=8082, max_tokens=8192,
    server_sampling={"temp": 0.7, "top-p": 0.8, "top-k": 20},
    # presence_penalty over 512 tokens prevents endless YAML (mlx_lm penalty windows default to 20 tokens).
    # Tested 2026-11-29: repetition 1.05/20 → loops; presence 0.5/512 → 5/5 clean; presence 1.0 → gibberish
    request_sampling={"temperature": 0.7, "top_p": 0.8, "top_k": 20,
                      "presence_penalty": 0.5, "presence_context_size": 512},
)
# Images: the same Qwen3.8-27B (the checkpoint contains the vision encoder), but served by mlx_vlm.server —
# mlx_lm.server drops the vision weights and rejects images ("Only 'text' content type is supported").
VISION = ModelConfig(
    name="vision", hf_id=DAILY.hf_id, port=8084, max_tokens=16384,
    request_sampling=dict(DAILY.request_sampling),
)
# Images are downscaled to at most 4 megapixels (A4 photo ≈ 2400×1700 — handwriting stays legible).
# Measured 2026-12-04 (12 MP phone photo): no limit 11,871 tokens / 54 s, with limit 4,042 tokens / 12 s, both correct.
VISION_MAX_PIXELS = 4 * 1024 * 1024
TARGETS: dict[str, ModelConfig] = {"daily": DAILY, "coder": CODER, "vision": VISION}

# Public model IDs of the gateway → (fixed target or None = auto routing, description)
PUBLIC_MODELS: dict[str, tuple[str | None, str]] = {
    "qwen-auto": (None, tr("Auto routing: Qwen3.8-27B (Daily) / Qwen3-Coder-30B (Coder)")),
    "qwen-daily": ("daily", tr("Qwen3.8-27B — questions, reasoning, texts")),
    "qwen-coder": ("coder", "Qwen3-Coder-30B-A3B — Code"),
    "qwen-vision": ("vision", tr("Qwen3.8-27B with image understanding — photos, screenshots, handwriting")),
    "qwen-fast": ("daily", tr("Qwen3.8-27B without thinking — quick answers to simple questions")),
}
NO_THINKING_MODELS = frozenset({"qwen-fast"})
# Not offered in Open WebUI's model picker but still usable (ops agents, old chats, tests): qwen-auto handles
# images (→ vision) and decides itself whether to think (triage) — since 2026-12-04
HIDDEN_MODELS = frozenset({"qwen-daily", "qwen-vision"})

# Network: models local only; gateway on loopback + loopback alias (Open WebUI in the cluster comes in through it).
# Deliberately NOT 0.0.0.0 — the gateway has no authentication.
MODEL_HOST = "127.0.0.1"
GATEWAY_PORT = 8083
GATEWAY_BIND_HOSTS = ("127.0.0.1", "10.254.254.254")
GATEWAY_URL = f"http://localhost:{GATEWAY_PORT}"
MAX_BODY_BYTES = 32_000_000          # Open WebUI sends images as base64 → generous, but bounded
MAX_OCR_BODY_BYTES = 150_000_000     # scanned PDFs (base64) for text recognition
UPSTREAM_TIMEOUT_S = 600

MLX_LM_SERVER = os.path.expanduser("~/.local/bin/mlx_lm.server")   # pipx install mlx-lm
MLX_VLM_SERVER = os.path.expanduser("~/.local/bin/mlx_vlm.server")  # pipx install mlx-vlm (see README: pins)
PROMPT_CACHE_BYTES = "2GB"
LOG_DIR = os.path.expanduser("~/Library/Logs")
CODER_LOG = os.path.join(LOG_DIR, "mlxlm-coder.log")
VISION_LOG = os.path.join(LOG_DIR, "mlxvlm-vision.log")
STATS_FILE = os.path.expanduser(os.environ.get("QWEN_STATS_FILE", os.path.join(LOG_DIR, "ai-gateway-stats.jsonl")))
STATS_MAX_BYTES = 10_000_000          # then rotated to *.1

# Memory: MemPalace as a local service (launchd: local-ai-platform.mempalace), loopback only, no token
MEMORY_URL = os.environ.get("QWEN_MEMORY_URL", "http://127.0.0.1:8765")
# Memory blocks per user message, re-sent byte-identical in later turns (keeps mlx_lm's prompt cache valid)
MEMORY_BLOCKS_FILE = os.path.expanduser(os.environ.get(
    "QWEN_MEMORY_BLOCKS_FILE", "~/Library/Application Support/ai-gateway/memory-blocks.json"))


# Runtime switches (read at call time so tests can set them)
def auto_triage() -> bool:
    """QWEN_AUTO_TRIAGE=0 disables qwen-auto's self-assessment (it then always thinks). On by default —
    temperature 0 for the decision plus a safety net (policies.needs_care), see policies.py."""
    return os.environ.get("QWEN_AUTO_TRIAGE", "1") != "0"


def think_budget_s() -> float:
    """Thinking budget for streamed chats (QWEN_THINK_BUDGET_S, default 60 s, 0 = off): if the model thinks longer,
    the gateway cuts the thinking and lets it answer directly using the reasoning so far."""
    try:
        return float(os.environ.get("QWEN_THINK_BUDGET_S", "60"))
    except ValueError:
        return 60.0


def coder_tools_enabled() -> bool:
    """QWEN_CODER_TOOLS=1: the coder gets ALL tools. Default: research tools only (policies.CODER_TOOLS)."""
    return os.environ.get("QWEN_CODER_TOOLS") == "1"


MEMORY_OWNER_FILE = os.path.expanduser(os.environ.get(
    "QWEN_MEMORY_OWNER_FILE", "~/Library/Application Support/ai-gateway/memory-owner"))


def memory_owner() -> str:
    """Open WebUI user id whose memories stay in the shared wing "chats" (QWEN_MEMORY_OWNER, else the file
    MEMORY_OWNER_FILE, outside the repo). Empty: every Open WebUI user gets an own wing."""
    if os.environ.get("QWEN_MEMORY_OWNER") is not None:
        return os.environ["QWEN_MEMORY_OWNER"].strip()
    try:
        with open(MEMORY_OWNER_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


GATEWAY_KEY_FILE = os.path.expanduser(os.environ.get(
    "QWEN_GATEWAY_KEY_FILE", "~/Library/Application Support/ai-gateway/api-key"))


def key_ring():
    """Keys the gateway accepts (gateway/auth.py): QWEN_GATEWAY_KEY (fixed), else the file GATEWAY_KEY_FILE outside
    the repo — one key per line, first = current, re-read on change (rotation without restart, ops/agents/rotate.py).
    No key: no key needed — only for a single-user box where the gateway is reachable from the Mac alone.
    With keys: every request except /health needs "Authorization: Bearer <key>" (OCR from Open WebUI: "token <key>");
    only then may the user header (X-OpenWebUI-User-Id) be trusted with several users."""
    from .auth import KeyRing
    if os.environ.get("QWEN_GATEWAY_KEY") is not None:
        return KeyRing(static=(os.environ["QWEN_GATEWAY_KEY"].strip(),))
    return KeyRing(GATEWAY_KEY_FILE)


METRICS_KEY_FILE = os.path.expanduser(os.environ.get(
    "QWEN_METRICS_KEY_FILE", "~/Library/Application Support/ai-gateway/metrics-key"))


def metrics_key_ring():
    """The key of Prometheus (docs/monitoring.md): it opens /metrics and nothing else, so the monitoring never holds a key
    that could use the models. No such key: /metrics stays closed."""
    from .auth import KeyRing
    return KeyRing(METRICS_KEY_FILE)


def gateway_key() -> str:
    """The current key (first line), "" if none — what local clients send."""
    keys = key_ring().keys()
    return keys[0] if keys else ""


def auth_headers() -> dict:
    """Headers for local clients of the gateway (ai chat, ops agents, live tests)."""
    key = gateway_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


def dashboard_headers() -> dict:
    """For what the gateway is doing right now, in /health."""
    from .auth import proof
    key = gateway_key()
    return {"X-Qwen-Dashboard": proof(key, time.time())} if key else {}


def memory_require_user() -> bool:
    """QWEN_MEMORY_REQUIRE_USER=1: requests without an Open WebUI user get no memory (several users)."""
    return os.environ.get("QWEN_MEMORY_REQUIRE_USER") == "1"


def memory_enabled() -> bool:
    """Recall memories and file chats (QWEN_MEMORY=0 disables both)."""
    return os.environ.get("QWEN_MEMORY", "1") == "1"


def coder_on_demand() -> bool:
    return os.environ.get("QWEN_CODER_ON_DEMAND", "1") == "1"


def coder_idle_minutes() -> float:
    return float(os.environ.get("QWEN_CODER_IDLE_MIN", "15"))


def vision_on_demand() -> bool:
    return os.environ.get("QWEN_VISION_ON_DEMAND", "1") == "1"


def vision_idle_minutes() -> float:
    return float(os.environ.get("QWEN_VISION_IDLE_MIN", "10"))


def one_on_demand() -> bool:
    """Keep only one of Coder/Vision loaded (QWEN_ONE_ON_DEMAND=0: both may stay resident). Daily ~16GB +
    Coder ~17GB + Vision ~16GB plus prompt caches and Docker do not fit into 64GB → swap."""
    return os.environ.get("QWEN_ONE_ON_DEMAND", "1") == "1"


def rival_wait_s() -> float:
    """QWEN_RIVAL_WAIT_S (default 180): how long Coder or Vision waits for the other one to finish its running requests
    before giving up (coder → Daily answers instead, image → error message)."""
    try:
        return float(os.environ.get("QWEN_RIVAL_WAIT_S", "180"))
    except ValueError:
        return 180.0


def server_cmd(m: ModelConfig) -> list[str]:
    """Start command for this model's server (mlx_lm.server, or mlx_vlm.server for images)."""
    if m.name == "vision":
        return [MLX_VLM_SERVER, "--model", m.hf_id, "--host", MODEL_HOST, "--port", str(m.port),
                "--max-tokens", str(m.max_tokens), "--max-pixels", str(VISION_MAX_PIXELS)]
    cmd = [MLX_LM_SERVER, "--model", m.hf_id, "--host", MODEL_HOST, "--port", str(m.port)]
    for k, v in m.server_sampling.items():
        cmd += [f"--{k}", str(v)]
    return cmd + ["--max-tokens", str(m.max_tokens), "--prompt-cache-bytes", PROMPT_CACHE_BYTES]


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "cmd" and sys.argv[2] in TARGETS:
        print(shlex.join(server_cmd(TARGETS[sys.argv[2]])))
    else:
        sys.exit(tr("Usage: {argv} cmd {{{targets}}}", argv=sys.argv[0], targets='|'.join(TARGETS)))
