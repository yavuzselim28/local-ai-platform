"""Umbau einer Chat-Completion-Anfrage, bevor sie an ein Modell geht — reine Funktion, ohne Seiteneffekte.

  - echte Modell-ID setzen (mlx_lm.server würde sonst ein fremdes Modell zusätzlich laden)
  - Sampling-Defaults des Ziels, nur wenn der Client nichts mitschickt
  - Coder: Sprachhinweis (antwortet sonst oft Englisch) und Open-WebUI-Tools entfernen (übereifrige Tool-Runden)
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import TARGETS

LANG_HINT = "Antworte immer in der Sprache der letzten Nachricht des Nutzers (Code-Kommentare ebenso)."
TOOL_KEYS = ("tools", "tool_choice", "parallel_tool_calls")


@dataclass(frozen=True)
class Prepared:
    body: dict
    tools_stripped: int      # Anzahl entfernter Tools (0 = keine)


def with_system_hint(messages: list[dict], hint: str) -> list[dict]:
    """Neue Nachrichtenliste: Hinweis an die System-Nachricht anhängen (einmalig) oder eine voranstellen."""
    msgs = list(messages)
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        if hint not in msgs[0]["content"]:
            msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\n\n" + hint}
        return msgs
    return [{"role": "system", "content": hint}] + msgs


def prepare_request(body: dict, target: str, coder_tools: bool = False) -> Prepared:
    """Gibt eine NEUE Anfrage zurück; das Original bleibt unverändert."""
    m = TARGETS[target]
    out = {**body, "model": m.hf_id}
    for k, v in m.request_sampling.items():
        out.setdefault(k, v)
    stripped = 0
    if target == "coder":
        out["messages"] = with_system_hint(body.get("messages") or [], LANG_HINT)
        if out.get("tools") and not coder_tools:
            stripped = len(out["tools"])
            for k in TOOL_KEYS:
                out.pop(k, None)
    return Prepared(out, stripped)
