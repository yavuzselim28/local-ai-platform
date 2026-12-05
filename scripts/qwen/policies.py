"""Umbau einer Chat-Completion-Anfrage, bevor sie an ein Modell geht — reine Funktion, ohne Seiteneffekte.

  - echte Modell-ID setzen (mlx_lm.server würde sonst ein fremdes Modell zusätzlich laden)
  - Sampling-Defaults des Ziels, nur wenn der Client nichts mitschickt
  - Vision: keine Tools (mlx_vlm.server)
  - ohne Denken: Hintergrundaufgaben von Open WebUI (Titel, Tags, Folgefragen) und das Modell qwen-fast.
    Gemessen 04.12.2026: Titel mit
    Denken 22,9 s / 376 Tokens, ohne 1,4 s / 17 Tokens, gleiches Ergebnis — mit Denken bremsten sie parallele Chats
  - Coder: Sprachhinweis (antwortet sonst oft Englisch) und nur Recherche-Tools durchlassen: Open WebUI schickt
    ~39 eingebaute Tools, der Coder rief daraus übereifrig z.B. create_tool auf (29.11.2026)
"""
from __future__ import annotations

import re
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


THINK_CUT_HINT = ("Deine Denkzeit ist abgelaufen. Das sind deine bisherigen Überlegungen — antworte jetzt direkt und "
                  "vollständig auf Basis davon, ohne erneut von vorn zu überlegen:\n\n")
THINK_CUT_CHARS = 8000   # nur das Ende der Überlegungen (dort steht meist der aktuelle Stand)


# Selbsteinschätzung für qwen-auto. Leichte Fragen 4–18 s schneller, schwere in neuen Chats ~5 s langsamer (zweite
# Anfrage liest den Prompt neu). Gemessen 05.12.2026: mit Alltags-Sampling (temperature 0.6) nur 11/24 richtig —
# aktuelle Fakten aus dem Gedächtnis, Fangfragen direkt. Darum: Entscheidung mit temperature 0, und ein
# Sicherheitsnetz (needs_care), das eine direkte Antwort in den gründlichen Weg umleitet. Damit 14/14.
# Die Anweisung steht NUR in der Anfrage ohne Denken: in der Denk-Anfrage antwortete das Modell sonst "[DENKEN]".
TRIAGE_MARKER = "[DENKEN"
TRIAGE_PEEK_CHARS = 8
TRIAGE_HINT = ("Wenn du die Frage sicher und vollständig direkt beantworten kannst, antworte direkt. Wenn sie "
               "Nachdenken braucht — Rechnung mit mehreren Schritten, Logik, Fangfrage, Analyse eines Textes oder "
               "Dokuments, Abwägung, Code — antworte ausschließlich mit [DENKEN] und nichts sonst.")


CURRENT_WORDS = re.compile(
    r"\b(noch|aktuell\w*|heute|gestern|morgen|gerade|derzeit|momentan|zurzeit|neueste\w*|kurs\w*|preis\w*|"
    r"lebt|gestorben|tot|wetter|nachrichten|news|ergebnis\w*|spielstand|stand|zuletzt|diese[nms]? (woche|monat|jahr))\b",
    re.IGNORECASE)
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def needs_care(question: str) -> bool:
    """Sicherheitsnetz für die Triage: Fragen zum aktuellen Stand (das Modell antwortete ohne Denken aus dem Gedächtnis)
    und Fragen mit mindestens zwei Zahlen (Rechen-/Fangfragen) nie direkt beantworten lassen. Irrt die Regel, kostet
    das nur Zeit (gründlicher Weg), nie Qualität."""
    return bool(CURRENT_WORDS.search(question)) or len(NUMBER.findall(question)) >= 2


def triage_request(body: dict) -> dict:
    """Anfrage ohne Denken mit Triage-Anweisung, Entscheidung ohne Zufall (das Original bleibt unverändert)."""
    out = {**body, "temperature": 0.0,
           "chat_template_kwargs": {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}}
    out["messages"] = with_system_hint(body.get("messages") or [], TRIAGE_HINT)
    return out


def after_think_cut(body: dict, reasoning: str) -> dict:
    """Zweite Anfrage nach abgebrochenem Denken: gleiche Frage, ohne Denken, Überlegungen als System-Hinweis."""
    out = {**body, "chat_template_kwargs": {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}}
    out["messages"] = with_system_hint(body.get("messages") or [], THINK_CUT_HINT + reasoning[-THINK_CUT_CHARS:])
    return out


def prepare_request(body: dict, target: str, coder_tools: bool = False, thinking: bool = True) -> Prepared:
    """Gibt eine NEUE Anfrage zurück; das Original bleibt unverändert."""
    m = TARGETS[target]
    out = {**body, "model": m.hf_id}
    for k, v in m.request_sampling.items():
        out.setdefault(k, v)
    if not thinking:   # eine ausdrückliche Vorgabe des Clients (enable_thinking) bleibt bestehen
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
