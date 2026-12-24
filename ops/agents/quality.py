"""Local reviews and a commit-specific release gate shared by checkouts on this Mac."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = Path.home() / "Library/Application Support/local-ai-platform/quality"
POLICY = 2          # part of every approval: raise it when the rules get stricter, then older approvals no longer count
# v1.5.0, already in operation: the release review starts here if nothing newer is approved. The commit, not the tag: a tag can be moved.
# It is no approval. Code that has not changed since then is only covered by the weekly full review, which does not block.
BASELINE = "aead6e4b99a50e74fcba796a5408a76221a601d6"
TAG = re.compile(r"refs/tags/v\d+\.\d+\.\d+")
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
CRITICAL = ("ops/agents/", "ops/lib.py", "ops/ops.py", "scripts/git-hooks/", "scripts/gateway/auth.py",
            "scripts/settings.py", "scripts/sops", "scripts/update", "secrets/", "argocd/", "charts/", "k8s/",
            "terraform/", ".sops.yaml", ".github/", ".codex/", "setup-mac.sh", "versions.json",
            # choose the cluster, stop processes, decide what is checked
            "scripts/cluster.sh", "scripts/free_ports.py", "scripts/start.sh", "scripts/ai-start.sh", "scripts/start_lock.sh",
            "scripts/ai-qwen",
            "scripts/launchd.sh", "scripts/quality-", "ops/install-", "ops/launchd/")
ROLE = ".codex/agents/quality-reviewer.toml"
LOCAL_REVIEW_S = 1800
# Runs in the target commit: its release agent has to refuse a release without approval, and to accept it with one
GATE_PROBE = """import sys, unittest.mock as m
sys.path.insert(0, 'ops')
import json, pathlib, tempfile
from agents import quality, release
quality.STORE = pathlib.Path(tempfile.mkdtemp())
if quality.approved('a' * 40):
    sys.exit('approved() accepts a commit without any record')
sha, tag, calls = 'a' * 40, 'v9.9.9', []
clean = dict(complete=True, summary='x', findings=[])
def record(*reviewers):
    quality.save(quality.STORE / 'approved' / (sha + '.json'), dict(sha=sha, policy=quality.POLICY, mode='release', checks=True,
                 critical=True, reviews={r: clean for r in reviewers}))
def git(*a, **k):
    return {'tag': (0, tag), 'rev-parse': (0, sha), 'ls-remote': (0, sha + '\\trefs/tags/' + tag),
            'show': (0, '{"open-webui": "1.0.0"}' if 'versions.json' in a[-1] else 'image: open-webui/open-webui:1.0.0')}.get(a[0], (0, ''))
def run():
    calls.clear()
    agent = m.MagicMock(dry_run=False)
    agent.r.checks = []
    agent.wait.return_value = True
    agent.webui_rollout.return_value = '1'
    agent.pinned_components.side_effect = lambda *a: calls.append('components')
    agent.backup_webui_db.side_effect = lambda *a: calls.append('backup') or m.MagicMock()
    fakes = dict(git=git, load_state=lambda n: {}, save_state=lambda *a: None,
                 log_change=lambda *a, **k: None, run=lambda *a, **k: (0, ''), argo_revision=lambda: 'old',
                 argo_app=lambda n: {'revision': 'b' * 40}, _image_tag=lambda *a: '1.0.0', apps_ready=lambda *a: True,
                 set_argo_revision=lambda r: calls.append(r) or (True, ''), http_json=lambda *a, **k: {})
    with m.patch.multiple(release, **fakes):
        release.ReleaseSync(agent).run()
    return list(calls)
refused = run()
record('codex')
partly = run()
record('codex', 'claude')
accepted = run()
sys.exit(f'without approval: {refused}, one reviewer missing: {partly}, with approval: {accepted}'
         if refused or partly or sha not in accepted else 0)
"""
ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, IndexError)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=30).rstrip("\n")


def resolve(ref):
    sha = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    if not SHA.fullmatch(sha):
        raise ValueError("Commit fehlt")
    return sha


def save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
    os.replace(out.name, path)


def progress(text):
    """Who is at work right now: in the terminal and, for runs started elsewhere, in a file to follow with tail -F."""
    line = f"{time.strftime('%H:%M:%S')} {text}"
    with contextlib.suppress(OSError):          # only a display, never a reason to stop
        print(line, file=sys.stderr, flush=True)
    with contextlib.suppress(OSError):
        path = STORE / "progress.log"
        with path.open("a" if path.is_file() and path.stat().st_size < 100_000 else "w") as out:
            out.write(line + "\n")


def blocking(result):
    """Only critical findings stop a release. High ones are listed and stay in the record."""
    return [f for f in result["findings"] if f["severity"] == "critical"]


def valid_review(result, accepted=()):
    """accepted: [{finding, reason}] of accept(). It covers exactly these findings."""
    from agents.quality_models import validate
    known = [a["finding"] for a in accepted if isinstance(a["reason"], str) and a["reason"].strip()]
    return validate(result)["complete"] and all(f in known for f in blocking(result))


def required(record):
    return ["codex", "claude"] if record["critical"] else ["codex"]


def approved(sha):
    """Only final release records count. A missing, stale or partial record is a denial."""
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return False
    try:
        record = json.loads((STORE / "approved" / (sha + ".json")).read_text())
        return (record["sha"] == sha and record["policy"] == POLICY and record["mode"] == "release"
                and record["checks"] is True and type(record["critical"]) is bool
                and "error" not in record and "blocked" not in record and "missing" not in record
                and all(valid_review(record["reviews"][k], record.get("accepted", ())) for k in required(record)))
    except ERRORS:
        return False


def base_for(sha, release):
    if release:
        # Never allow an arbitrary unreviewed local tag to shorten the review.
        for ancestor in git("rev-list", "--first-parent", "--skip=1", "--max-count=500", sha).splitlines():
            if ancestor == BASELINE or (STORE / "approved" / (ancestor + ".json")).is_file() and approved(ancestor):
                return ancestor
        return None
    return next(iter(git("rev-list", "--parents", "-1", sha).split()[1:]), None)


def changed(base, sha):
    if not base:
        return git("ls-tree", "-r", "--name-only", "-z", sha).split("\0")
    return git("diff", "--no-renames", "--name-only", "-z", base, sha).split("\0")


@contextlib.contextmanager
def snapshot(sha):
    """Git hooks export their index and repo. Do not let these leak into test repositories."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "checkout"
        subprocess.run(["git", "clone", "-q", "--local", "--no-checkout", str(ROOT), str(path)],
                       check=True, timeout=60, env=env)
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "checkout", "-q", "--detach", sha],
                       check=True, timeout=60, cwd=path, env=env)
        yield path, env


def checks(sha):
    """The check script of the commit itself: one changed only in the working tree must not decide. It is a critical path."""
    with snapshot(sha) as (path, env):
        subprocess.run(["bash", "scripts/quality-check.sh"], cwd=path, env=env, check=True, timeout=300)


def gate_works(sha):
    """Does the release agent of this commit ask for the approval? Tried out, not searched for in the text."""
    with snapshot(sha) as (path, env):
        p = subprocess.run([sys.executable, "-c", GATE_PROBE], cwd=path, env=env, capture_output=True, text=True, timeout=60)
    if p.returncode:
        print(p.stderr[-600:], file=sys.stderr)
    return p.returncode == 0


def report(record):
    print(json.dumps(record, ensure_ascii=False, indent=2))     # first: saving can fail, e.g. disk full
    save(STORE / "reports" / (record["sha"] + "-" + record["mode"] + ".json"), record)
    save(STORE / "latest.json", record)
    if record.get("missing"):
        print(f"Prüfer ausgefallen — {record.get('error')}. Erneut versuchen: ai quality --release (fertige Teile bleiben)"
              if record["mode"] == "release" else f"Prüfer ausgefallen — {record.get('error')}")
    for name, result in record["reviews"].items():
        for f in result["findings"]:
            if f["severity"] == "high":
                print(f"Hoher Befund, sperrt nicht ({name}): {f['location']}\n  {' '.join(f['reason'].split())[:300]}")
    if record["mode"] == "release":
        print("Release freigegeben" if approved(record["sha"]) else "Release gesperrt")
        if record.get("blocked") and not not_acceptable(record):
            print("Jeden kritischen Befund am Code prüfen: beheben oder mit Begründung akzeptieren (ai quality --accept)")


def not_acceptable(record):
    """Why the critical findings of this release review cannot be accepted, "" if they can."""
    if record["mode"] != "release" or record["policy"] != POLICY or record["checks"] is not True:
        return "keine vollständige Release-Prüfung nach den aktuellen Regeln"
    if "error" in record or "missing" in record or not all(record["reviews"].get(k, {}).get("complete") for k in required(record)):
        return "die Prüfung ist nicht vollständig, alle Pflichtprüfer müssen fertig sein"
    if not any(blocking(record["reviews"][k]) for k in required(record)):
        return "kein kritischer Befund zu akzeptieren, bitte neu prüfen: ai quality --release"
    return ""


def accept(sha):
    """The owner takes responsibility for each critical finding of the last release review of exactly this commit, with a reason."""
    if not sys.stdin.isatty():
        raise ValueError("Befunde akzeptiert nur ein Mensch im Terminal")
    if approved(sha):
        print(f"Freigabe vorhanden: {sha}")
        return 0
    path = STORE / "reports" / (sha + "-release.json")
    if not path.is_file():
        raise ValueError("Für diesen Commit gibt es keine Release-Prüfung: ai quality --release")
    record = json.loads(path.read_text())
    if record["sha"] != sha or (why := not_acceptable(record)):
        raise ValueError(why if record["sha"] == sha else "Der Bericht gehört zu einem anderen Commit")
    findings = [(k, f) for k in required(record) for f in blocking(record["reviews"][k])]
    accepted = []
    for n, (name, f) in enumerate(findings, 1):
        print(f"\n[{n}/{len(findings)}] {name}: {f['location']}\n{f['reason']}\nVorschlag: {f['fix']}")
        reason = input("Warum ist das vertretbar? (leer = abbrechen) ").strip()
        if not reason:
            print("Abgebrochen, nichts akzeptiert.")
            return 1
        accepted.append({"finding": f, "reason": reason})
    if input(f"\n{len(accepted)} Befunde für {sha[:7]} akzeptieren und freigeben? Zur Bestätigung {sha[:7]} eingeben: ").strip() != sha[:7]:
        print("Abgebrochen, nichts akzeptiert.")
        return 1
    record.pop("blocked", None)
    record.update(accepted=accepted, accepted_at=int(time.time()))
    save(STORE / "approved" / (sha + ".json"), record)
    print("Release freigegeben" if approved(sha) else "Release gesperrt")
    return 0 if approved(sha) else 1


def review(sha, mode, provider=None, base=None, reuse=False, seconds=LOCAL_REVIEW_S):
    from agents.quality_models import ask, material
    release = mode == "release"
    if release and reuse and approved(sha):
        print(f"Freigabe vorhanden: {sha}")
        return 0
    if release:
        (STORE / "approved" / (sha + ".json")).unlink(missing_ok=True)
        # accept() reads the report: after an aborted run the old one must not bring the approval back
        (STORE / "reports" / (sha + "-release.json")).unlink(missing_ok=True)
    record = dict(sha=sha, mode=mode, policy=POLICY, timestamp=int(time.time()), reviews={}, checks=False)
    end = "Abgebrochen"         # also after Ctrl+C
    progress(f"── {'Release-Prüfung' if release else 'Prüfung'} {sha[:7]}")
    try:
        if release:
            progress("Offline-Tests laufen …")
            checks(sha)
            record["checks"] = True
            progress("Offline-Tests bestanden")
            if not gate_works(sha):
                raise ValueError("Der Release-Agent der Zielversion verlangt keine Freigabe")
        if not base and mode != "full":
            base = base_for(sha, release)
        paths = changed(base, sha)
        critical = any(p.startswith(CRITICAL) for p in paths)
        record.update(base=base, critical=critical)
        providers = (["codex", "claude"] if critical else ["codex"]) if release else [provider or ("codex" if mode == "full" else "local")]
        if release:
            progress("Prüfer: " + ", ".join(name.capitalize() for name in providers))
        content = material(sha, base, paths)
        options = dict(role=git("show", f"{sha}:{ROLE}"), seconds=seconds, cache=STORE / "parts", parts=record.setdefault("parts", []), say=progress)
        for name in providers:
            try:
                result = ask(name, content, **options)
            except ERRORS as exc:
                if name != "local" and not provider:
                    record["missing"] = name       # local Qwen cannot replace it, so end here and say why
                raise RuntimeError(f"{name}: {exc}") from exc
            record["reviews"][name] = result
            if not valid_review(result):
                record["blocked"] = ", ".join([*filter(None, [record.get("blocked")]), name])
                if not release or not result["complete"]:
                    break               # a release review goes on: all findings at once, each can be fixed or accepted
        if "blocked" in record:
            end = f"Fertig: gesperrt durch {record['blocked']}"
            return 1
        if release:
            save(STORE / "approved" / (sha + ".json"), record)
        end = "Fertig: nichts Kritisches"
        return 0
    except ERRORS as exc:
        record["error"] = str(exc)[:400]
        end = f"Abgebrochen: {record['error']}"
        return 2
    finally:
        progress(end)
        report(record)


def push(lines):
    branches, tags = [], set()
    for line in lines:
        _, local, remote, old = line.split()
        if not local.strip("0"):
            if TAG.fullmatch(remote):
                raise ValueError("Release-Tag darf nicht gelöscht werden")
            continue
        sha = resolve(local)
        if TAG.fullmatch(remote):
            if old.strip("0") and old != local:
                raise ValueError("Release-Tag darf nicht verschoben werden")
            tags.add(sha)
        elif remote.startswith("refs/heads/"):
            branches.append(sha)
    for sha in branches:
        checks(sha)         # no review: a model must not delay or block the way back of an ops agent
    for sha in sorted(tags):
        if review(sha, "release", reuse=True):
            return 1
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="ai quality")
    provider = p.add_mutually_exclusive_group()
    for name in ("local", "codex", "claude"):
        provider.add_argument("--" + name, dest="provider", action="store_const", const=name)
    mode = p.add_mutually_exclusive_group()
    for name in ("full", "release", "accept", "status", "watch"):
        mode.add_argument("--" + name, action="store_true")
    mode.add_argument("--pre-push", action="store_true", help=argparse.SUPPRESS)
    return p


def main(args=None):
    a = build_parser().parse_args(args)
    if a.provider and (a.release or a.accept or a.status or a.watch or a.pre_push):
        raise ValueError("Reviewer nur für Einzelprüfungen auswählbar")
    from agents import quality_watch
    if a.watch:
        return quality_watch.watch(STORE)
    sha = resolve("HEAD")
    if a.status:
        print(f"HEAD {sha} · {'freigegeben' if approved(sha) else 'keine Freigabe'}")
        latest = STORE / "latest.json"
        print(latest.read_text() if latest.is_file() else "Noch keine Prüfung.")
        return 0
    if a.release and git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Nicht eingecheckte Änderungen. Freigabe nur für einen sauberen Commit.")
    STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = list(sys.stdin) if a.pre_push else []
    tags = any(TAG.fullmatch(ref) for line in lines for ref in line.split()[2:3])
    if a.pre_push and not tags:
        return push(lines)      # writes nothing shared, so no lock: it can be the way back of an ops agent
    lockname = "release.lock" if a.release or a.accept or tags else "review.lock"
    with (STORE / lockname).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.pre_push:
            return push(lines)
        if a.accept:
            return accept(sha)
        if a.full:
            return review(sha, "full", a.provider)
        if a.release:
            quality_watch.open_window(STORE)
            result = 2
            try:
                result = review(sha, "release")
            finally:
                quality_watch.announce(result)
            return result
        return review(sha, "diff", a.provider)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "ops"))
    try:
        sys.exit(main())
    except ERRORS as error:
        print(f"Qualitätsprüfung abgebrochen: {error}", file=sys.stderr)
        sys.exit(2)
