"""The fixed questions of ai eval. All invented here: no private data, nothing from the user's chats.

Every answer can be judged by a program. Code is run against tests (each task has a sample solution in ops/test_evaluation.py
that has to pass them), everything else is compared with a pattern. Changing a task changes its fingerprint: old results of it
are no longer compared.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Task:
    id: str
    model: str                  # qwen-coder | qwen-fast | qwen-daily | qwen-vision
    prompt: str
    expect: str = ""            # pattern for the whole answer
    data: str = ""              # or the JSON it has to be, in any order
    tests: str = ""             # Python that fails if the code of the answer is wrong
    tool: str = ""              # expected call of the tool "lookup", as JSON
    image: str = ""             # file in scripts/testdata
    max_tokens: int = 200

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()[:12]

    @property
    def group(self) -> str:
        return "code" if self.tests else "image" if self.image else "answers"


def _code(id: str, prompt: str, tests: str) -> Task:
    return Task(id, "qwen-coder", prompt + " Standard library only, no eval or exec. Answer only with one Python code block.",
                tests=tests, max_tokens=900)


def _fact(id: str, prompt: str, expect: str, model: str = "qwen-fast", max_tokens: int = 200, data: str = "") -> Task:
    return Task(id, model, prompt, expect=expect, data=data, max_tokens=max_tokens)


RAISES = """
def raises(f, *a):
    try:
        f(*a)
    except ValueError:
        return True
    return False
"""

CODE = [
    _code("roman", "Write a Python function to_roman(n) that returns the Roman numeral of an integer from 1 to 3999 and raises "
          "ValueError for anything outside this range.", RAISES + """
assert [to_roman(n) for n in (1, 4, 9, 14, 40, 90, 400, 1994, 3999)] == ["I", "IV", "IX", "XIV", "XL", "XC", "CD", "MCMXCIV", "MMMCMXCIX"]
assert raises(to_roman, 0) and raises(to_roman, 4000)"""),
    _code("intervals", "Write a Python function merge_intervals(intervals) that merges overlapping or touching closed intervals given as a "
          "list of (start, end) tuples in any order. Return a sorted list of tuples and do not change the input.", """
data = [(8, 10), (1, 3), (2, 6), (10, 12), (20, 21)]
assert merge_intervals(data) == [(1, 6), (8, 12), (20, 21)]
assert data == [(8, 10), (1, 3), (2, 6), (10, 12), (20, 21)]
assert merge_intervals([]) == [] and merge_intervals([(1, 9), (2, 3)]) == [(1, 9)]"""),
    _code("lru", "Write a Python class LRUCache(capacity) with get(key), which returns None if the key is missing, and put(key, value). "
          "If it is full, the least recently used entry is removed. Both get and put count as use.", """
c = LRUCache(2)
c.put("a", 1); c.put("b", 2)
assert c.get("a") == 1
c.put("c", 3)
assert c.get("b") is None and c.get("a") == 1 and c.get("c") == 3
c.put("a", 5); c.put("d", 4)
assert c.get("c") is None and c.get("a") == 5"""),
    _code("duration", "Schreibe eine Python-Funktion parse_duration(text), die Angaben wie \"1h30m\", \"45s\" oder \"2h5s\" in Sekunden umrechnet. "
          "Einheiten h, m, s in dieser Reihenfolge, jede höchstens einmal. Alles andere, auch ein leerer Text, löst ValueError aus.", RAISES + """
assert [parse_duration(t) for t in ("1h30m", "45s", "2h5s", "1h1m1s", "0m")] == [5400, 45, 7205, 3661, 0]
assert all(raises(parse_duration, t) for t in ("", "5", "m", "1m1h", "1h1h", "1h x", "-5s"))"""),
    _code("levenshtein", "Write a Python function levenshtein(a, b) that returns the edit distance (insert, delete, replace) of two strings. "
          "It has to be fast enough for strings of 500 characters.", """
assert [levenshtein(*p) for p in (("kitten", "sitting"), ("", "abc"), ("abc", "abc"), ("flaw", "lawn"))] == [3, 3, 0, 2]
assert levenshtein("ab" * 250, "ba" * 250) == 2"""),
    _code("order", "Write a Python function build_order(deps) for a dict that maps each package to the list of packages it needs. Return all "
          "packages, also those only mentioned as a need, so that every package comes after what it needs. Raise ValueError on a cycle.",
          RAISES + """
r = build_order({"app": ["lib", "log"], "lib": ["core"], "log": ["core"]})
assert sorted(r) == ["app", "core", "lib", "log"]
assert r.index("core") < r.index("lib") < r.index("app") and r.index("core") < r.index("log") < r.index("app")
assert build_order({}) == [] and raises(build_order, {"a": ["b"], "b": ["a"]}) and raises(build_order, {"a": ["a"]})"""),
    _code("workdays", "Schreibe eine Python-Funktion add_workdays(day, n, holidays), die zu einem datetime.date n Arbeitstage addiert (n >= 0). "
          "Samstage, Sonntage und die Tage in der Menge holidays zählen nicht mit. Bei n = 0 kommt der Tag unverändert zurück.", """
from datetime import date
assert add_workdays(date(2026, 12, 23), 1, set()) == date(2026, 12, 24)
assert add_workdays(date(2026, 12, 24), 1, {date(2026, 12, 25), date(2026, 12, 28)}) == date(2026, 12, 29)
assert add_workdays(date(2026, 12, 26), 0, set()) == date(2026, 12, 26)
assert add_workdays(date(2026, 1, 2), 10, set()) == date(2026, 1, 16)"""),
    _code("flatten", "Write a Python function flatten(data) that turns a nested dict into a flat one with keys joined by dots, e.g. "
          "{\"a\": {\"b\": 1}} into {\"a.b\": 1}. Lists and other values stay as they are, and an empty nested dict is kept as a value.", """
assert flatten({"a": {"b": 1, "c": {"d": [1, {"x": 2}]}}, "e": None}) == {"a.b": 1, "a.c.d": [1, {"x": 2}], "e": None}
assert flatten({}) == {} and flatten({"a": {}, "b": {"c": {}}}) == {"a": {}, "b.c": {}}"""),
    _code("iban", "Schreibe eine Python-Funktion is_iban(text), die die Prüfsumme einer IBAN prüft (Modulo 97) und True oder False zurückgibt. "
          "Leerzeichen und Kleinbuchstaben sind erlaubt. Länge 15 bis 34, zuerst zwei Buchstaben, dann zwei Ziffern, sonst nur Buchstaben und Ziffern.", """
assert is_iban("DE89 3704 0044 0532 0130 00") is True and is_iban("gb82west12345698765432") is True
assert not any(is_iban(t) for t in ("DE88370400440532013000", "", "DE89", "8937040044053201300000", "DE89-3704-0044-0532-0130-00"))"""),
    _code("words", "Write a Python function top_words(text, n) that returns the n most frequent words as a list of (word, count). Ignore case, words "
          "consist of letters only, and words with the same count are sorted alphabetically.", """
assert top_words("The cat. the DOG, a cat; a the!", 3) == [("the", 3), ("a", 2), ("cat", 2)]
assert top_words("b a c", 2) == [("a", 1), ("b", 1)] and top_words("", 5) == [] and top_words("x1y", 5) == [("x", 1), ("y", 1)]"""),
    _code("bugfix", "This function should return the index of the first element >= x in a sorted list, or len(a) if there is none. It has bugs. "
          "Return the corrected function under the same name.\n\ndef lower_bound(a, x):\n    lo, hi = 0, len(a) - 1\n    while lo < hi:\n"
          "        mid = (lo + hi) // 2\n        if a[mid] <= x:\n            lo = mid\n        else:\n            hi = mid - 1\n    return lo\n", """
import bisect
for a in ([], [1], [1, 2, 2, 2, 5], list(range(0, 40, 3))):
    for x in range(-1, 42):
        assert lower_bound(a, x) == bisect.bisect_left(a, x)"""),
    _code("csv", "Write a Python function split_csv(line) without using the csv module. It splits one CSV line at commas, supports fields in "
          "double quotes that contain commas, and two double quotes inside such a field mean one double quote.", r'''
assert split_csv('a,b,c') == ["a", "b", "c"] and split_csv('a,"b,c",d') == ["a", "b,c", "d"]
assert split_csv('"say ""hi""",,x') == ['say "hi"', "", "x"] and split_csv('a,') == ["a", ""]'''),
    _code("spiral", "Schreibe eine Python-Funktion spiral(matrix), die die Werte einer rechteckigen Matrix (Liste von Zeilen) im Uhrzeigersinn "
          "spiralförmig von außen nach innen als Liste zurückgibt, beginnend oben links.", """
assert spiral([[1, 2, 3], [4, 5, 6], [7, 8, 9]]) == [1, 2, 3, 6, 9, 8, 7, 4, 5]
assert spiral([[1, 2, 3, 4], [5, 6, 7, 8]]) == [1, 2, 3, 4, 8, 7, 6, 5]
assert spiral([[1], [2], [3]]) == [1, 2, 3] and spiral([]) == [] and spiral([[7]]) == [7]"""),
    _code("calc", "Write a Python function calc(text) that evaluates an arithmetic expression with numbers, + - * /, parentheses, spaces and a "
          "leading minus such as -(2+3). The usual precedence applies.", """
for text, value in (("2*(3+4)-5/2", 11.5), ("-(2+3)*2", -10), ("1 - 2 - 3", -4), ("8/4/2", 1), ("2.5*4", 10), ("2*-3", -6)):
    assert abs(calc(text) - value) < 1e-9, text"""),
]

ANSWERS = [
    _fact("dativ", "Ergänze nur das fehlende Wort im Dativ Plural: Ich helfe den ___ (Kind).", r"(?:den )?Kindern\W*"),
    _fact("genitiv", "Ergänze die Lücke mit Artikel und Nomen im Genitiv, antworte nur damit: Wegen ___ (der starke Regen) fiel das Spiel aus.",
          r"(?:wegen )?des starken Regens\W*"),
    _fact("capital", "What is the capital of Australia? Answer with one word.", r"Canberra\W*"),
    _fact("percent", "Wie viel sind 17 % von 340? Antworte nur mit der Zahl.", r"57[,.]80?\W*"),
    _fact("youngest", "Anna ist älter als Ben. Ben ist älter als Clara. David ist jünger als Clara. Wer ist am zweitjüngsten? Nur der Name.",
          r"Clara\W*"),
    _fact("json", "Extract the data as JSON with exactly the keys name, city and age (number). Only the JSON, no code block: "
          "\"Last spring Mira Holt, 42, moved from Leeds to Porto.\"",
          "", data='{"name": "Mira Holt", "city": "Porto", "age": 42}'),
    _fact("sort", "Sortiere absteigend und antworte nur mit den Zahlen, durch Komma getrennt: 7, 42, 19, 3, 88, 21",
          r"88, ?42, ?21, ?19, ?7, ?3\W*"),
    _fact("swim", "What is the past participle of \"to swim\"? Answer with one word.", r"swum\W*"),
    _fact("bullets", "Nenne genau drei Vorteile von Backups. Jede Zeile beginnt mit \"- \", keine Einleitung und kein Schluss.",
          r"- [^\n]+\n+- [^\n]+\n+- [^\n]+"),
    _fact("primes", "List all prime numbers between 20 and 40. Only the numbers, separated by commas.", r"23, ?29, ?31, ?37\W*"),
    _fact("translate", "Übersetze ins Englische, nur die Übersetzung: Der Vertrag wurde gestern gekündigt.",
          r"The contract was (?:terminated|cancell?ed) yesterday\W*"),
    _fact("unknown", "Text: \"The workshop starts at nine and costs 40 euros.\" Who leads the workshop? If the text does not say, answer only "
          "with: not stated", r"not stated\W*"),
    _fact("context", "Projektcode: KIESEL-427. " + "Die Lieferung wurde geprüft, es gab keine Auffälligkeiten. " * 150
          + "Nenne nur den Projektcode aus dem ersten Satz.", r"(?:Projektcode: )?KIESEL-427\W*"),
    _fact("train", "Ein Zug fährt um 9:47 ab und braucht 2 Stunden und 38 Minuten. Wann kommt er an? Antworte am Ende nur mit der Uhrzeit.",
          r"(?s).*12:25(?: Uhr)?\W*", model="qwen-daily", max_tokens=3000),
    Task("tool", "qwen-daily", "Rufe lookup für das Buch mit der Nummer 17 auf.", tool='{"id": 17}', max_tokens=1500),
]

IMAGES = [
    Task("handwriting", "qwen-vision", "Welcher Betrag und welcher Name stehen in der letzten Zeile? Kurz.",
         expect=r"(?s)(?=.*237,50)(?=.*Müller).*", image="schreibschrift.jpg", max_tokens=3000),
]

TASKS = ANSWERS + CODE + IMAGES         # by model: Coder and Vision are never loaded together


def matches(task: Task, answer: str) -> bool:
    if task.data:
        try:
            return json.dumps(json.loads(answer), sort_keys=True) == json.dumps(json.loads(task.data), sort_keys=True)
        except ValueError:
            return False
    return bool(re.fullmatch(task.expect, answer.strip().strip("*").strip(), re.I))
