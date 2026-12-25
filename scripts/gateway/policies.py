"""Rewrite a chat completion request before it goes to a model — pure functions, no side effects.

  - set the real model ID (mlx_lm.server would otherwise load another model in addition)
  - the target's sampling defaults, only if the client sends none
  - vision: no tools (mlx_vlm.server)
  - text models (daily/coder): images in the history replaced by a text note (research follow-up after an image)
  - no thinking: Open WebUI background tasks (title, tags, follow-ups) and the qwen-fast model.
    Measured 2026-12-04: title with
    thinking 22.9 s / 376 tokens, without 1.4 s / 17 tokens, same result — with thinking they slowed parallel chats
  - who the assistant is (IDENTITY_HINT): a local AI on this machine — asked "where are you from?" it said
    "from the cloud" (2026-12-23), wrong for a model that runs locally
  - today's date in the system message, plus a rule to check dated sources against it (2026-12-05: without it the
    model called a release three weeks ago "upcoming" and gave the wrong weekday). Date only, no time: the system message changes once a day, so the prompt cache stays
    valid all day.
  - coder: language hint (otherwise often answers in English) and research tools only: Open WebUI sends
    ~39 built-in tools, and the coder eagerly called e.g. create_tool (2026-11-29)
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass

from .config import NO_THINKING_MODELS, TARGETS
from .routing import IMAGE_PART_TYPES, text_of

LANG_HINT = "Antworte immer in der Sprache der letzten Nachricht des Nutzers (Code-Kommentare ebenso)."
TOOL_KEYS = ("tools", "tool_choice", "parallel_tool_calls")
# Tools the coder may keep (names of Open WebUI's built-in tools, open_webui/tools/builtin.py):
# web search + read page (current docs/APIs/error messages) and read uploaded files
CODER_TOOLS = frozenset({"search_web", "fetch_url", "list_chat_files", "view_file", "grep_chat_files",
                         "query_chat_files"})


# Fixed text (no date, no names): keeps the system message stable, so the prompt cache stays valid.
# Honest about web search: search terms and fetched pages do go out to the internet.
IDENTITY_HINT = ("Du bist ein KI-Assistent, der vollständig lokal auf diesem Rechner läuft — auf offenen Qwen-Modellen, "
                 "ohne Cloud-Dienst. Gespräche und Dokumente werden nur hier verarbeitet und gespeichert. Nur wenn du "
                 "die Websuche oder eine Webseite nutzt, gehen Suchbegriffe bzw. Adressen ins Internet. Wenn jemand "
                 "fragt, wer oder wo du bist, sag das so.")


WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November",
          "Dezember")


# Measured 2026-12-05: after a web search (answered without thinking) the model repeated an October article's
# "release in six weeks" although it knew today's date — 3/3 wrong; with SOURCE_DATE_HINT 3/3 right.
SOURCE_DATE_HINT = ("Suchergebnisse und Quellen können älter sein als heute: Beziehe Angaben wie „bald“, "
                    "„in sechs Wochen“ oder „noch nicht erschienen“ auf das Datum der Quelle und gleiche sie mit dem "
                    "heutigen Datum ab, bevor du antwortest.")


def date_hint(today: datetime.date) -> str:
    day = f"Heute ist {WEEKDAYS[today.weekday()]}, der {today.day}. {MONTHS[today.month - 1]} {today.year}."
    return f"{day} {SOURCE_DATE_HINT}"


def tool_name(tool: dict) -> str:
    return (tool.get("function") or {}).get("name") or tool.get("name") or ""


IMAGE_NOTE = "[Bild – Beschreibung siehe frühere Antwort]"


def strip_images(messages: list[dict]) -> list[dict]:
    """New message list without image parts (Daily/Coder reject images); content with images becomes plain text."""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES for p in c):
            texts = [p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"]
            m = {**m, "content": "\n".join(t for t in [*texts, IMAGE_NOTE] if t)}
        out.append(m)
    return out


@dataclass(frozen=True)
class Prepared:
    body: dict
    tools_stripped: int      # number of removed tools (0 = none)


def with_system_hint(messages: list[dict], hint: str) -> list[dict]:
    """New message list: append a hint to the system message (once) or prepend one."""
    msgs = list(messages)
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        if hint not in msgs[0]["content"]:
            msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\n\n" + hint}
        return msgs
    return [{"role": "system", "content": hint}] + msgs


THINK_CUT_HINT = ("Deine Denkzeit ist abgelaufen. Das sind deine bisherigen Überlegungen — antworte jetzt direkt und "
                  "vollständig auf Basis davon, ohne erneut von vorn zu überlegen:\n\n")
THINK_CUT_CHARS = 8000   # only the end of the reasoning (that is usually where the current state is)


# Self-assessment for qwen-auto. Easy questions 4–18 s faster, hard ones in new chats ~5 s slower (the second
# request reads the prompt again). Measured 2026-12-05: with everyday sampling (temperature 0.6) only 11/24 right —
# current facts answered from memory, trick questions answered directly. Hence: decision at temperature 0, plus a
# safety net (needs_care) that reroutes a direct answer to the thorough path. With that 14/14.
# The instruction is ONLY in the no-thinking request: in the thinking request the model otherwise answered "[DENKEN]".
TRIAGE_MARKER = "[DENKEN"
TRIAGE_PEEK_CHARS = 8
TRIAGE_MAX_BYTES = 1_000_000     # of a stream without any text: enough, pass it on
TRIAGE_HINT = ("Wenn du die Frage sicher und vollständig direkt beantworten kannst, antworte direkt. Wenn sie "
               "Nachdenken braucht — Rechnung mit mehreren Schritten, Logik, Fangfrage, Analyse eines Textes oder "
               "Dokuments, Abwägung, Code — antworte ausschließlich mit [DENKEN] und nichts sonst.")


CURRENT_WORDS = re.compile(
    r"\b(noch|aktuell\w*|heute|gestern|morgen|gerade|derzeit|momentan|zurzeit|neueste\w*|kurs\w*|preis\w*|"
    r"lebt|gestorben|tot|wetter|nachrichten|news|ergebnis\w*|spielstand|stand|zuletzt|diese[nms]? (woche|monat|jahr))\b",
    re.IGNORECASE)
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def needs_care(question: str) -> bool:
    """Safety net for triage: never let questions about the current state (the model answered from memory without
    thinking) or questions with at least two numbers (arithmetic/trick questions) be answered directly. If the rule
    is wrong it only costs time (thorough path), never quality."""
    return bool(CURRENT_WORDS.search(question)) or len(NUMBER.findall(question)) >= 2


@dataclass
class Thinking:
    allowed: bool           # may the model think at all?
    careful: bool           # question that must not be answered without thinking (needs_care)
    fast_safety: bool       # qwen-fast thinks after all, because of `careful`


def thinking_for(requested: str, how: str, messages: list[dict]) -> Thinking:
    last_user_i = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    # If tool results already follow the question (web search), the model has fresh data → no safety net
    fresh_data = any(m.get("role") == "tool" for m in messages[last_user_i + 1:])
    careful = last_user_i >= 0 and not fresh_data and needs_care(text_of(messages[last_user_i].get("content")))
    # qwen-fast never thinks — except for questions about the current state ("lebt … noch?"): answered from
    # memory without thinking they were out of date (2026-12-23). The thinking path searches first.
    fast_safety = requested in NO_THINKING_MODELS and how != "aufgabe" and careful
    return Thinking(how != "aufgabe" and (requested not in NO_THINKING_MODELS or fast_safety), careful, fast_safety)


def triage_request(body: dict) -> dict:
    """No-thinking request with the triage instruction, decision without randomness (the original stays unchanged)."""
    out = {**body, "temperature": 0.0,
           "chat_template_kwargs": {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}}
    out["messages"] = with_system_hint(body.get("messages") or [], TRIAGE_HINT)
    return out


def after_think_cut(body: dict, reasoning: str) -> dict:
    """Second request after cut-off thinking: same question, no thinking, reasoning so far as a system hint."""
    out = {**body, "chat_template_kwargs": {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}}
    out["messages"] = with_system_hint(body.get("messages") or [], THINK_CUT_HINT + reasoning[-THINK_CUT_CHARS:])
    return out


def prepare_request(body: dict, target: str, coder_tools: bool = False, thinking: bool = True,
                    today: datetime.date | None = None) -> Prepared:
    """Returns a NEW request; the original stays unchanged."""
    m = TARGETS[target]
    out = {**body, "model": m.hf_id}
    out["messages"] = with_system_hint(with_system_hint(body.get("messages") or [], IDENTITY_HINT),
                                       date_hint(today or datetime.date.today()))
    for k, v in m.request_sampling.items():
        out.setdefault(k, v)
    if not thinking:   # an explicit client setting (enable_thinking) is kept
        out["chat_template_kwargs"] = {"enable_thinking": False, **(body.get("chat_template_kwargs") or {})}
    stripped = 0
    if target == "vision":   # mlx_vlm.server: don't pass Open WebUI tools through (image chats without tools)
        stripped = len(out.get("tools") or [])
        for k in TOOL_KEYS:
            out.pop(k, None)
    else:
        out["messages"] = strip_images(out["messages"])
    if target == "coder":
        out["messages"] = with_system_hint(out["messages"], LANG_HINT)
        if out.get("tools") and not coder_tools:
            kept = [t for t in out["tools"] if tool_name(t) in CODER_TOOLS]
            stripped = len(out["tools"]) - len(kept)
            if kept:
                out["tools"] = kept
            else:
                for k in TOOL_KEYS:
                    out.pop(k, None)
    return Prepared(out, stripped)
