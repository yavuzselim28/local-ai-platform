"""The list of known risks: what the reviews found, and what was decided about it. It never blocks a release.

One file for all checkouts of this Mac (quality.STORE/risks.json). A finding is open until it is fixed or accepted with a
reason. An acceptance is not for ever: after REMIND_DAYS, or as soon as the file has changed, it is to be looked at again.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from i18n import moment, tr  # noqa: E402

REMIND_DAYS = 30
LEVELS = ["critical", "high", "medium", "low"]
# Share of common words in the reasons of two findings about the same place. Measured on 14 reviews by two reviewers: the same
# defect has 0.34 to 0.57, different ones reach 0.43. In doubt a second entry: a new defect must not vanish behind a decision.
SAME, SAME_DECIDED = 0.34, 0.5
FILE = re.compile(r"[\w./-]+\.(?:py|sh|zsh|ya?ml|json|toml|md|tpl|tmpl|txt)\b")


def files(location: str) -> list[str]:
    return sorted(set(FILE.findall(location)))


def _names(location: str) -> set[str]:
    """Functions and classes in a location, e.g. "ops/a.py: Agent.run_all()"."""
    words = re.findall(r"\w{3,}\(?", FILE.sub(" ", location))
    return {w.rstrip("(") for w in words if "_" in w or w.endswith("(") or w[1:] != w[1:].lower()}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d]{4,}", text.lower()))


def same(item: dict, finding: dict) -> bool:
    if item["location"] == finding["location"] and item["reason"] == finding["reason"]:
        return True
    if not set(files(item["location"])) & set(files(finding["location"])):
        return False
    a, b = _names(item["location"]), _names(finding["location"])
    if a and b and not a & b:
        return False
    x, y = _words(item["reason"]), _words(finding["reason"])
    return len(x & y) >= (SAME if item["status"] == "open" else SAME_DECIDED) * max(1, min(len(x), len(y)))


def load(store: Path) -> list[dict]:
    path = store / "risks.json"
    return json.loads(path.read_text()) if path.is_file() else []


@contextlib.contextmanager
def editing(store: Path):
    """The list, saved at the end. Reviews of two checkouts may finish at the same time."""
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (store / "risks.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        items = load(store)             # an unreadable list is an error, never replaced by an empty one
        yield items
        with tempfile.NamedTemporaryFile("w", dir=store, delete=False) as out:
            json.dump(items, out, ensure_ascii=False, indent=2)
        os.replace(out.name, store / "risks.json")


def _event(item: dict, status: str, commit: str, note: str = "") -> None:
    item.update(status=status, commit=commit, decided=int(time.time()))
    item["history"].append({"time": item["decided"], "status": status, "commit": commit, "note": note})


def _add(items: list[dict], finding: dict, reviewer: str, sha: str) -> dict:
    now = int(time.time())
    item = next((i for i in items if same(i, finding)), None)
    if item is None:
        item = {"id": max((i["id"] for i in items), default=0) + 1, **finding, "reviewers": [], "first": now, "history": []}
        items.append(item)
        _event(item, "open", sha)
    elif item["status"] == "fixed":
        _event(item, "open", sha, "found again")
    worse = LEVELS.index(finding["severity"]) < LEVELS.index(item["severity"])
    if worse:
        item.update(severity=finding["severity"], reason=finding["reason"], fix=finding["fix"])
        if item["status"] == "accepted":        # accepted was something smaller
            _event(item, "open", sha, "found again, more severe")
    if item["status"] == "open":
        item["commit"] = sha
    item["last"] = now
    item["reviewers"] = sorted({*item["reviewers"], reviewer})
    return item


def record(store: Path, review: dict) -> None:
    """Take over the findings of one review. Local Qwen is left out: too many of its findings are none."""
    found = [(name, f) for name, result in review["reviews"].items() if name != "local" for f in result["findings"]]
    if found:
        with editing(store) as items:
            for name, finding in found:
                _add(items, finding, name, review["sha"])


def accept(store: Path, sha: str, accepted: list[tuple[str, dict, str]]) -> None:
    """[(reviewer, finding, reason)] of ai quality --accept."""
    with editing(store) as items:
        for name, finding, reason in accepted:
            _event(_add(items, finding, name, sha), "accepted", sha, reason)


def fixed(store: Path, ids: list[int], sha: str) -> None:
    with editing(store) as items:
        known = {i["id"]: i for i in items}
        if missing := [str(n) for n in ids if n not in known]:
            raise ValueError(tr("Not in the list: {ids}", ids=", ".join(missing)))
        for n in ids:
            _event(known[n], "fixed", sha)


def why_again(item: dict, git) -> str:
    """Why an accepted risk has to be looked at again, "" if not."""
    if time.time() - item["decided"] > REMIND_DAYS * 86400:
        return tr("accepted more than {days} days ago", days=REMIND_DAYS)
    paths = files(item["location"])
    try:
        touched = paths and git("diff", "--name-only", item["commit"], "HEAD", "--", *paths)
    except Exception:  # noqa: BLE001 — e.g. the commit is gone: rather ask once too often
        touched = True
    return tr("the file has changed since then") if touched else ""


def to_decide(items: list[dict], git) -> list[tuple[dict, str]]:
    """[(item, why again)]: open ones and acceptances that have run out, the most severe first."""
    found = [(i, "" if i["status"] == "open" else why_again(i, git)) for i in items if i["status"] != "fixed"]
    return sorted(((i, why) for i, why in found if i["status"] == "open" or why), key=lambda x: (LEVELS.index(x[0]["severity"]), x[0]["id"]))


def _line(item: dict) -> str:
    return f"  R{item['id']:<4} {item['severity']:8}  {item['location']}\n        {' '.join(item['reason'].split())[:200]}"


def show(store: Path, git) -> None:
    items = load(store)
    todo = to_decide(items, git)
    waiting = {i["id"] for i, _why in todo}
    calm = [i for i in items if i["status"] == "accepted" and i["id"] not in waiting]
    print(tr("Known risks: {todo} to decide, {accepted} accepted, {fixed} fixed", todo=len(todo), accepted=len(calm),
             fixed=sum(i["status"] == "fixed" for i in items)))
    if todo:
        print("\n" + tr("To decide"))
    for item, why in todo:
        print(_line(item) + (f"\n        → {why}" if why else ""))
    if calm:
        print("\n" + tr("Accepted"))
    for item in calm:
        last = item["history"][-1]
        print(_line(item) + "\n        → " + tr("{when}, commit {commit}: {note}", when=moment(last["time"]), commit=last["commit"][:7], note=last["note"]))
    if todo:
        print("\n" + tr("Decide: ai quality --decide · fixed: ai quality --fixed NUMBER"))


def decide(store: Path, sha: str, git) -> int:
    """Go through the list. Every answer is saved at once."""
    if not sys.stdin.isatty():
        raise ValueError(tr("only a human in a terminal accepts findings"))
    todo = to_decide(load(store), git)
    for n, (item, why) in enumerate(todo, 1):
        print(f"\n[{n}/{len(todo)}]\n{_line(item)}" + (f"\n        → {why}" if why else ""))
        print("        " + tr("Suggestion: {fix}", fix=item["fix"]))
        answer = input(tr("a = accept, f = fixed, Enter = later, q = quit: ")).strip().lower()
        if answer == "q":
            break
        if answer == "f":
            fixed(store, [item["id"]], sha)
        elif answer == "a":
            if note := input(tr("Why is that acceptable? (empty = later) ")).strip():
                with editing(store) as items:
                    _event(next(i for i in items if i["id"] == item["id"]), "accepted", sha, note)
    print(tr("{n} still to decide", n=len(to_decide(load(store), git))))
    return 0
