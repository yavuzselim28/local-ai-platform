"""Umbau einer Chat-Completion-Anfrage, bevor sie an ein Modell geht — reine Funktion, ohne Seiteneffekte.

  - echte Modell-ID setzen (mlx_lm.server würde sonst ein fremdes Modell zusätzlich laden)
  - Sampling-Defaults des Ziels, nur wenn der Client nichts mitschickt
  - Vision: keine Tools (mlx_vlm.server)
  - Hintergrundaufgaben von Open WebUI (Titel, Tags, Folgefragen): ohne Denken. Gemessen 04.12.2026: Titel mit
    Denken 22,9 s / 376 Tokens, ohne 1,4 s / 17 Tokens, gleiches Ergebnis — mit Denken bremsten sie parallele Chats
  - Coder: Sprachhinweis (antwortet sonst oft Englisch) und nur Recherche-Tools durchlassen: Open WebUI schickt
    ~39 eingebaute Tools, der Coder rief daraus übereifrig z.B. create_tool auf (29.11.2026)
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import TARGETS

LANG_HINT = "Antworte immer in der Sprache der letzten Nachricht des Nutzers (Code-Kommentare ebenso)."
TOOL_KEYS = ("tools", "tool_choice", "parallel_tool_calls")
# Werkzeuge, die der Coder behalten darf (Namen der eingebauten Open-WebUI-Tools, open_webui/tools/builtin.py):
# Websuche + Seite lesen (aktuelle Doku/APIs/Fehlermeldungen) und hochgeladene Dateien lesen
CODER_TOOLS = frozenset({"search_web", "fetch_url", "list_chat_files", "view_file", "grep_chat_files",
                         "query_chat_files"})


def tool_name(tool: dict) -> str:
    return (tool.get("function") or {}).get("name") or tool.get("name") or ""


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


def prepare_request(body: dict, target: str, coder_tools: bool = False, background: bool = False) -> Prepared:
    """Gibt eine NEUE Anfrage zurück; das Original bleibt unverändert."""
    m = TARGETS[target]
    out = {**body, "model": m.hf_id}
    for k, v in m.request_sampling.items():
        out.setdefault(k, v)
    if background:   # eine ausdrückliche Vorgabe des Clients (enable_thinking) bleibt bestehen
        out["chat_template_kwargs"] = {"enable_thinking": False, **(body.get("chat_template_kwargs") or {})}
    stripped = 0
    if target == "vision":   # mlx_vlm.server: Open-WebUI-Tools nicht durchreichen (Bild-Chats ohne Werkzeuge)
        stripped = len(out.get("tools") or [])
        for k in TOOL_KEYS:
            out.pop(k, None)
    if target == "coder":
        out["messages"] = with_system_hint(body.get("messages") or [], LANG_HINT)
        if out.get("tools") and not coder_tools:
            kept = [t for t in out["tools"] if tool_name(t) in CODER_TOOLS]
            stripped = len(out["tools"]) - len(kept)
            if kept:
                out["tools"] = kept
            else:
                for k in TOOL_KEYS:
                    out.pop(k, None)
    return Prepared(out, stripped)
