"""Gemeinsame Routing-Regeln für ai-chat (chat.py) und den qwen-auto Router (qwen_router.py).

route(text, last) → "coder" oder "daily". Reiner Keyword/Pattern-Check, kein Modell-Call.
"""
import re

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
CODE_VERBS = r"\b(write|fix|refactor|optimi[sz]e|convert|implement|debug|review|explain this) (a |the |my |this )?(code|function|script|query|class|regex|test|bug|error|program)"
CODE_VERBS_DE = r"\b(schreib|erstell|bau|implementier|programmier|refaktorier|debugg|optimier)\w*\b.{0,40}\b(funktion|methode|klasse|skript|script|programm|code|regex|test|algorithmus)"


def route(text: str, last: str | None) -> str:
    score = sum(2 for p in STRONG_CODE if re.search(p, text, re.I | re.M))
    words = re.findall(r"[\w+/#.-]+", text.lower())
    # Bindestrich-Komposita ("Python-Funktion", "Java-Klasse") zusätzlich in Teile zerlegen
    words += [part for w in words if "-" in w for part in w.split("-") if part]
    score += sum(2 if w in TECH_WORDS else 1 if w in CODE_WORDS or (w.startswith(CODE_STEMS) and not w.startswith(STEM_EXCEPTIONS)) else 0 for w in words)
    if re.search(CODE_VERBS, text, re.I) or re.search(CODE_VERBS_DE, text, re.I):
        score += 2
    if score >= 2:
        return "coder"
    # laufendes Coding-Gespräch: ein einzelnes Coding-Signal reicht, um beim Coder zu bleiben
    if last == "coder" and score >= 1:
        return "coder"
    # short follow-up ("now add tests", "make it shorter") stays with the previous model
    if last and len(words) <= 6:
        return last
    return "daily"
