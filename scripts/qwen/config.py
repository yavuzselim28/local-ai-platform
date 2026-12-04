"""Zentrale Konfiguration des lokalen Qwen-Stacks — die EINZIGE Stelle für Modelle, Ports und Parameter.

Wird vom Router, von ai-chat, ai-stats und (per CLI) von ai-qwen.sh genutzt:
  python3 scripts/qwen/config.py cmd daily    → Startbefehl für den Daily-Server
"""
from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelConfig:
    name: str                    # "daily" | "coder" | "vision"
    hf_id: str                   # Modell im HF-Cache (mlx-community/…)
    port: int
    max_tokens: int              # Server-Default; Open WebUI schickt kein Limit (mlx_lm-Default 512 schneidet ab)
    server_sampling: dict = field(default_factory=dict)   # CLI-Defaults des mlx_lm.server
    request_sampling: dict = field(default_factory=dict)  # vom Router gesetzt, falls der Client nichts schickt


DAILY = ModelConfig(
    name="daily", hf_id="mlx-community/Qwen3.8-27B-4bit", port=8081, max_tokens=16384,  # Reasoning zählt mit
    server_sampling={"temp": 0.6, "top-p": 0.95, "top-k": 20},
    request_sampling={"temperature": 0.6, "top_p": 0.95, "top_k": 20},
)
CODER = ModelConfig(
    name="coder", hf_id="mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit", port=8082, max_tokens=8192,
    server_sampling={"temp": 0.7, "top-p": 0.8, "top-k": 20},
    # presence_penalty über 512 Tokens verhindert Endlos-YAML (mlx_lm-Penalty-Fenster sind per Default 20 Tokens).
    # Getestet 29.11.2026: repetition 1.05/20 → Schleifen; presence 0.5/512 → 5/5 sauber; presence 1.0 → Kauderwelsch
    request_sampling={"temperature": 0.7, "top_p": 0.8, "top_k": 20,
                      "presence_penalty": 0.5, "presence_context_size": 512},
)
# Bilder: dasselbe Qwen3.8-27B (der Checkpoint enthält den Vision-Encoder), aber über mlx_vlm.server —
# mlx_lm.server verwirft die Vision-Gewichte und lehnt Bilder ab ("Only 'text' content type is supported").
VISION = ModelConfig(
    name="vision", hf_id=DAILY.hf_id, port=8084, max_tokens=16384,
    request_sampling=dict(DAILY.request_sampling),
)
# Bilder werden auf höchstens 4 Megapixel verkleinert (A4-Foto ≈ 2400×1700 — Handschrift bleibt lesbar).
# Gemessen 04.12.2026 (12-MP-Handyfoto): ohne Limit 11.871 Tokens / 54 s, mit Limit 4.042 Tokens / 12 s, beide fehlerfrei.
VISION_MAX_PIXELS = 4 * 1024 * 1024
TARGETS: dict[str, ModelConfig] = {"daily": DAILY, "coder": CODER, "vision": VISION}

# Öffentliche Modell-IDs des Routers → (festes Ziel oder None = Auto-Routing, Beschreibung)
PUBLIC_MODELS: dict[str, tuple[str | None, str]] = {
    "qwen-auto": (None, "Auto-Routing: Qwen3.8-27B (Daily) / Qwen3-Coder-30B (Coder)"),
    "qwen-daily": ("daily", "Qwen3.8-27B — Fragen, Reasoning, Texte"),
    "qwen-coder": ("coder", "Qwen3-Coder-30B-A3B — Code"),
    "qwen-vision": ("vision", "Qwen3.8-27B mit Bildverständnis — Fotos, Screenshots, Handschrift"),
    "qwen-fast": ("daily", "Qwen3.8-27B ohne Nachdenken — schnelle Antworten auf einfache Fragen"),
}
NO_THINKING_MODELS = frozenset({"qwen-fast"})
# Nicht in der Auswahl von Open WebUI, aber weiter nutzbar (Ops-Agenten, alte Chats, Tests): qwen-auto übernimmt
# Bilder (→ Vision) und denkt bei Bedarf selbst (Triage) — seit 04.12.2026
HIDDEN_MODELS = frozenset({"qwen-daily", "qwen-vision"})

# Netzwerk: Modelle nur lokal; Router lokal + Loopback-Alias (darüber kommt Open WebUI aus dem Cluster).
# Bewusst NICHT 0.0.0.0 — der Router hat keine Authentifizierung.
MODEL_HOST = "127.0.0.1"
ROUTER_PORT = 8083
ROUTER_BIND_HOSTS = ("127.0.0.1", "10.254.254.254")
ROUTER_URL = f"http://localhost:{ROUTER_PORT}"
MAX_BODY_BYTES = 32_000_000          # Open WebUI schickt Bilder als base64 → großzügig, aber begrenzt
MAX_OCR_BODY_BYTES = 150_000_000     # gescannte PDFs (base64) zur Texterkennung
UPSTREAM_TIMEOUT_S = 600

MLX_LM_SERVER = os.path.expanduser("~/.local/bin/mlx_lm.server")   # pipx install mlx-lm
MLX_VLM_SERVER = os.path.expanduser("~/.local/bin/mlx_vlm.server")  # pipx install mlx-vlm (siehe README: Pins)
PROMPT_CACHE_BYTES = "2GB"
LOG_DIR = os.path.expanduser("~/Library/Logs")
CODER_LOG = os.path.join(LOG_DIR, "mlxlm-coder.log")
VISION_LOG = os.path.join(LOG_DIR, "mlxvlm-vision.log")
STATS_FILE = os.path.expanduser(os.environ.get("QWEN_STATS_FILE", os.path.join(LOG_DIR, "qwen-router-stats.jsonl")))
STATS_MAX_BYTES = 10_000_000          # danach rotiert nach *.1

# Gedächtnis: MemPalace als lokaler Dienst (launchd: com.yavuz.mempalace), nur Loopback, ohne Token
MEMORY_URL = os.environ.get("QWEN_MEMORY_URL", "http://127.0.0.1:8765")


# Laufzeit-Schalter (zur Aufrufzeit gelesen, damit Tests sie setzen können)
def auto_triage() -> bool:
    """QWEN_AUTO_TRIAGE=1 schaltet die Selbsteinschätzung von qwen-auto ein. Standard AUS seit 05.12.2026: Mit dem
    Sampling aus dem Alltag (temperature 0.6) nur 11/24 richtige Entscheidungen — Fragen zum aktuellen Stand
    (lebt X noch, DAX heute) aus dem Gedächtnis beantwortet statt gesucht, Fangfragen ohne Nachdenken."""
    return os.environ.get("QWEN_AUTO_TRIAGE", "0") == "1"


def think_budget_s() -> float:
    """Denk-Budget für gestreamte Chats (QWEN_THINK_BUDGET_S, Standard 60 s, 0 = aus): Denkt das Modell länger,
    bricht der Router das Denken ab und lässt es mit den bisherigen Überlegungen direkt antworten."""
    try:
        return float(os.environ.get("QWEN_THINK_BUDGET_S", "60"))
    except ValueError:
        return 60.0


def coder_tools_enabled() -> bool:
    """QWEN_CODER_TOOLS=1: Coder bekommt ALLE Tools. Standard: nur Recherche-Tools (policies.CODER_TOOLS)."""
    return os.environ.get("QWEN_CODER_TOOLS") == "1"


def memory_enabled() -> bool:
    """Erinnerungen suchen und Chats ablegen (QWEN_MEMORY=0 schaltet beides ab)."""
    return os.environ.get("QWEN_MEMORY", "1") == "1"


def coder_on_demand() -> bool:
    return os.environ.get("QWEN_CODER_ON_DEMAND", "1") == "1"


def coder_idle_minutes() -> float:
    return float(os.environ.get("QWEN_CODER_IDLE_MIN", "15"))


def vision_on_demand() -> bool:
    return os.environ.get("QWEN_VISION_ON_DEMAND", "1") == "1"


def vision_idle_minutes() -> float:
    return float(os.environ.get("QWEN_VISION_IDLE_MIN", "10"))


def server_cmd(m: ModelConfig) -> list[str]:
    """Startbefehl für den Modell-Server dieses Modells (mlx_lm.server bzw. mlx_vlm.server für Bilder)."""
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
        sys.exit(f"Nutzung: {sys.argv[0]} cmd {{{'|'.join(TARGETS)}}}")
