"""Routing-Regeln: daily vs. coder (vs. vision). Reiner Keyword/Pattern-Check (Punktesystem), kein Modell-Call.

Bilder gehen immer an vision — auch bei fest gewähltem Modell und bei Folgefragen (Open WebUI schickt das Bild
im Verlauf mit; Daily und Coder lehnen Bilder ab).

  route(text, last)      → Ziel für eine einzelne Nachricht (last = Ziel der vorherigen Nachricht)
  pick_target(messages)  → Ziel für einen ganzen Verlauf (Open WebUI schickt die History mit)
  choose_target(body)    → (Ziel, "fest"|"auto") für eine Chat-Completion-Anfrage

Punkte: starke Muster (Codeblock, Stacktrace, Dateiname, Fehlername …) und Sprach-/Toolnamen je 2,
Coding-Vokabular und DE/TR-Wortstämme je 1, Aufforderungen ("schreib … Funktion") 2.
≥2 → coder; im laufenden Coding-Gespräch reicht 1; kurze Follow-ups (≤6 Wörter) bleiben beim letzten Ziel –
aber nur, wenn sie wie ein Follow-up aussehen (Bezugswort wie "es"/"das"/"it", "jetzt", "mach …").
Eine kurze, eigenständige Frage ("Was kann ich heute kochen?") geht zurück zu daily.
"""
from __future__ import annotations

import re

from .config import PUBLIC_MODELS, TARGETS

STRONG_CODE = [
    r"```", r"Traceback \(most recent call last\)", r"\bat [\w.$]+\(.*:\d+\)",  # code fence, stack traces
    r"^\s*(def|class|import|from \S+ import|function|const|let|var|public|private|func|fn|package)\b",
    r"^\s*(\$|#)\s*(kubectl|docker|helm|git|npm|pip|brew|curl|python3?|go|cargo)\b",
    r"[\w/.-]+\.(py|js|ts|tsx|jsx|go|rs|java|kt|swift|c|cpp|h|sh|zsh|rb|php|sql|ya?ml|json|toml|tf|dockerfile)\b",
    r"\b\w+Error\b|\bexception\b|\bsegfault\b|\bstack ?trace\b|\bexit code \d+",
    r"[{};]\s*$", r"\bhello[ ,-]?world\b",
]
# languages / tools: one mention is enough to count as coding (score 2)
TECH_WORDS = set(
    "python javascript typescript golang rust java swift kotlin c++ c# php ruby html css react vue node "
    "sql regex bash zsh shell dockerfile docker kubectl helm terraform yaml json git npm pip "
    "code coding coden programm program programmieren".split()
)
# general coding vocabulary (score 1 each)
CODE_WORDS = set(
    "function method class bug debug refactor script compile compiler implement unit test tests "
    "api endpoint query database schema kubernetes commit merge rebase pipeline ci/cd variable loop "
    "array dict async await deploy manifest cron algorithm div dispatcher handler secret secrets pod pods "
    "configmap".split()
)
# Turkish / German stems, matched as word prefixes (kodda, hatası, Fehlermeldung …)
CODE_STEMS = ("kod", "fonksiyon", "hata", "betik", "skript", "funktion", "fehler", "programmier")
# Alltagswörter, die mit einem Stem beginnen, aber nichts mit Code zu tun haben
STEM_EXCEPTIONS = ("funktionier", "kodak")
# Bezugs-/Fortsetzungswörter: kurze Nachricht mit einem davon bezieht sich auf die vorige Antwort
FOLLOWUP_WORDS = set(
    "es dies diese dieser dieses diesen davon dazu daran damit darin darauf dafür jetzt nun nochmal stattdessen "
    "mach mache füge ändere ändern kürzer länger besser schneller einfacher ausführlicher genauer weiter "
    "it this that these those them now again instead add make change rename shorter longer simpler same too "
    "bu bunu şunu onu şimdi tekrar ekle yap değiştir kısalt ok okay".split()
)
# "das" als Pronomen ("Wie funktioniert das?"), nicht als Artikel vor einem Nomen ("das Wetter")
DAS_PRONOUN = r"\b[Dd]as\b(?!\s+[A-ZÄÖÜ])"
CODE_VERBS = (r"\b(write|fix|refactor|optimi[sz]e|convert|implement|debug|review|explain this) (a |the |my |this )?"
              r"(code|function|script|query|class|regex|test|bug|error|program)")
CODE_VERBS_DE = (r"\b(schreib|erstell|bau|implementier|programmier|refaktorier|debugg|optimier)\w*\b.{0,40}"
                 r"\b(funktion|methode|klasse|skript|script|programm|code|regex|test|algorithmus)")


def word_score(w: str) -> int:
    if w in TECH_WORDS:
        return 2
    return 1 if w in CODE_WORDS or (w.startswith(CODE_STEMS) and not w.startswith(STEM_EXCEPTIONS)) else 0


def route(text: str, last: str | None = None) -> str:
    score = sum(2 for p in STRONG_CODE if re.search(p, text, re.I | re.M))
    words = re.findall(r"[\w+/#.-]+", text.lower())
    # Bindestrich-Komposita ("Python-Funktion", "Java-Klasse") zusätzlich in Teile zerlegen
    words += [part for w in words if "-" in w for part in w.split("-") if part]
    score += sum(word_score(w) for w in words)
    if re.search(CODE_VERBS, text, re.I) or re.search(CODE_VERBS_DE, text, re.I):
        score += 2
    if score >= 2:
        return "coder"
    # laufendes Coding-Gespräch: ein einzelnes Coding-Signal reicht, um beim Coder zu bleiben
    if last == "coder" and score >= 1:
        return "coder"
    # short follow-up ("now add tests", "make it shorter") stays with the previous model;
    # a short self-contained question without reference to the previous answer does not
    if last and len(words) <= 6 and is_followup(text, words):
        return last
    return "daily"


def is_followup(text: str, words: list[str]) -> bool:
    return any(w in FOLLOWUP_WORDS for w in words) or bool(re.search(DAS_PRONOUN, text))


# ── Verlauf und Anfrage ───────────────────────────────────────
def text_of(content) -> str:
    """OpenAI-content kann String oder Liste von Parts sein (Text/Bild)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


IMAGE_PART_TYPES = ("image_url", "input_image", "image")


def has_images(messages: list[dict]) -> bool:
    return any(isinstance(m.get("content"), list) and
               any(isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES for p in m["content"])
               for m in messages)


def is_background_task(messages: list[dict]) -> bool:
    """Open WebUI schickt Hintergrundaufgaben (Titel, Tags, Folgefragen, Suchanfragen) als normale Chat-Anfrage.
    Sie beginnen alle mit '### Task:'."""
    for m in reversed(messages):
        if m.get("role") == "user":
            return text_of(m.get("content")).lstrip().startswith("### Task:")
    return False


def pick_target(messages: list[dict]) -> str:
    users = [text_of(m.get("content")) for m in messages if m.get("role") == "user"]
    if not users:
        return "daily"
    last = None
    for u in users[:-1]:  # Route der früheren Nachrichten (älteste zuerst) als "last" weiterreichen
        last = route(u, last)
    return route(users[-1], last)


# feste Modell-IDs: öffentliche (qwen-daily/qwen-coder) und echte HF-IDs
FORCED: dict[str, str] = {m.hf_id: name for name, m in TARGETS.items() if name != "vision"}  # gleiche HF-ID wie daily
FORCED.update({mid: tgt for mid, (tgt, _) in PUBLIC_MODELS.items() if tgt})


def choose_target(body: dict) -> tuple[str, str]:
    requested = body.get("model", "qwen-auto")
    messages = body.get("messages") or []
    if has_images(messages):
        return "vision", "bild"
    if is_background_task(messages):
        # VOR den festen Modellen: Open WebUI schickt Titel/Tags mit dem gewählten Modell (qwen-fast, qwen-coder …).
        # Enthalten den Chatverlauf (oft mit Code) → würden sonst den Coder laden (17–24 GB) nur für einen Titel
        return "daily", "aufgabe"
    if requested in FORCED:
        return FORCED[requested], "fest"
    return pick_target(messages), "auto"

