"""Routing rules: daily vs. coder (vs. vision). Pure keyword/pattern check (scoring), no model call.

Images go to vision — also with a fixed model and for follow-ups (Open WebUI sends the image along in the history;
Daily and Coder reject images). Exception: a follow-up without a new image that asks for research ("recherchiere",
"such im Internet" …) or already carries tool results goes to daily ("recherche"), because vision runs without tools.
The old images are then replaced by a text note (policies.strip_images); the image description is in the earlier
vision answer. 2026-12-08: "Mach kurz eine Recherche" after a cartoon landed on vision, which answered "no internet
access" and invented the context.

  route(text, last)      → target for a single message (last = target of the previous message)
  pick_target(messages)  → target for a whole conversation (Open WebUI sends the history)
  choose_target(body)    → (target, "fest"|"auto"|"aufgabe") for a chat completion request

Points: strong patterns (code block, stack trace, file name, error name …) and language/tool names 2 each,
coding vocabulary and DE/TR word stems 1 each, requests ("schreib … Funktion") 2.
≥2 → coder; in an ongoing coding conversation 1 is enough; short follow-ups (≤6 words) stay with the last target –
but only if they look like a follow-up (reference word like "es"/"das"/"it", "jetzt", "mach …").
A short, self-contained question ("Was kann ich heute kochen?") goes back to daily.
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
# everyday words that start with a stem but have nothing to do with code
STEM_EXCEPTIONS = ("funktionier", "kodak")
# reference/continuation words: a short message containing one refers to the previous answer
FOLLOWUP_WORDS = set(
    "es dies diese dieser dieses diesen davon dazu daran damit darin darauf dafür jetzt nun nochmal stattdessen "
    "mach mache füge ändere ändern kürzer länger besser schneller einfacher ausführlicher genauer weiter "
    "it this that these those them now again instead add make change rename shorter longer simpler same too "
    "bu bunu şunu onu şimdi tekrar ekle yap değiştir kısalt ok okay".split()
)
# "das" as a pronoun ("Wie funktioniert das?"), not as an article before a noun ("das Wetter")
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
    # also split hyphenated compounds ("Python-Funktion", "Java-Klasse") into parts
    words += [part for w in words if "-" in w for part in w.split("-") if part]
    score += sum(word_score(w) for w in words)
    if re.search(CODE_VERBS, text, re.I) or re.search(CODE_VERBS_DE, text, re.I):
        score += 2
    if score >= 2:
        return "coder"
    # ongoing coding conversation: a single coding signal is enough to stay with the coder
    if last == "coder" and score >= 1:
        return "coder"
    # short follow-up ("now add tests", "make it shorter") stays with the previous model;
    # a short self-contained question without reference to the previous answer does not
    if last and len(words) <= 6 and is_followup(text, words):
        return last
    return "daily"


def is_followup(text: str, words: list[str]) -> bool:
    return any(w in FOLLOWUP_WORDS for w in words) or bool(re.search(DAS_PRONOUN, text))


# ── History and request ───────────────────────────────────────
def text_of(content) -> str:
    """OpenAI content can be a string or a list of parts (text/image)."""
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


def last_user_has_image(messages: list[dict]) -> bool:
    users = [m for m in messages if m.get("role") == "user"]
    return bool(users) and has_images(users[-1:])


# Research requests in a follow-up (DE/EN). Deliberately specific: "Was steht da?" must stay with vision.
RESEARCH = re.compile(
    r"recherch|\binternet\b|\bim (?:web|netz)\b|\bonline\b|\bgoogle|websuche|\bweb ?search|nachschlagen|"
    r"\bschlag\w* (?:\w+ )?nach\b|\bsuch\w* (?:\w+ )?(?:im|online|nach)\b|\bsearch (?:the|online|for)\b|"
    r"\blook (?:\w+ )?up\b|\bquellen?\b", re.I)


def wants_research(messages: list[dict]) -> bool:
    """Follow-up after an image that needs the web: research words, or tool results already follow the question
    (Open WebUI sends search results back in the same conversation → the tool loop must stay on daily)."""
    last_user_i = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    if last_user_i < 0:
        return False
    if any(m.get("role") == "tool" for m in messages[last_user_i + 1:]):
        return True
    return bool(RESEARCH.search(text_of(messages[last_user_i].get("content"))))


def is_background_task(messages: list[dict]) -> bool:
    """Open WebUI sends background tasks (title, tags, follow-ups, search queries) as normal chat requests.
    They all start with '### Task:'."""
    for m in reversed(messages):
        if m.get("role") == "user":
            return text_of(m.get("content")).lstrip().startswith("### Task:")
    return False


def pick_target(messages: list[dict]) -> str:
    users = [text_of(m.get("content")) for m in messages if m.get("role") == "user"]
    if not users:
        return "daily"
    last = None
    for u in users[:-1]:  # pass the route of earlier messages (oldest first) on as "last"
        last = route(u, last)
    return route(users[-1], last)


# fixed model IDs: public ones (qwen-daily/qwen-coder) and real HF IDs
FORCED: dict[str, str] = {m.hf_id: name for name, m in TARGETS.items() if name != "vision"}  # same HF ID as daily
FORCED.update({mid: tgt for mid, (tgt, _) in PUBLIC_MODELS.items() if tgt})


def choose_target(body: dict) -> tuple[str, str]:
    requested = body.get("model", "qwen-auto")
    messages = body.get("messages") or []
    if has_images(messages):
        if not last_user_has_image(messages) and wants_research(messages):
            return "daily", "recherche"
        return "vision", "bild"
    if is_background_task(messages):
        # BEFORE the fixed models: Open WebUI sends title/tags with the selected model (qwen-fast, qwen-coder …).
        # They contain the chat history (often with code) → would otherwise load the coder (17–24 GB) just for a title
        return "daily", "aufgabe"
    if requested in FORCED:
        return FORCED[requested], "fest"
    return pick_target(messages), "auto"

