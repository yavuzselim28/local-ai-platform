# Ops-Agenten

Kleines „Ops-Team“, das Patches und Zustand des lokalen Setups übernimmt. Die Arbeit machen feste,
getestete Abläufe; das lokale KI-Modell fasst nur zusammen (dort sind Fehler harmlos).

```
              ┌──────────────────────┐
  launchd ──► │  Koordinator (ops.py)│  täglich 9:30 / sonntags 10:00
              └──────────┬───────────┘
     ┌──────────────┬────┴─────────┬──────────────┐
     ▼              ▼              ▼              ▼
 🩺 Health      🔧 Patch       📰 Scout       📋 Reporter
 prüft Zustand  Updates mit    liest Release  Bericht + macOS-
 + Updates      Backup/Test/   Notes (KI oder Benachrichtigung
                Rollback       Stichworte)    (KI-Zusammenfassung)
```

| Agent | Datei | Aufgabe |
|---|---|---|
| Health | `agents/health.py` | Docker/K8s, Pods (Container-Status + Neustarts seit letztem Lauf), Platte/Swap/RAM, KI-Stack inkl. Gedächtnis (MemPalace), Repo, verfügbare Updates. Ändert nichts. |
| Patch | `agents/patch.py` | **daily:** Brew (ohne Docker Desktop). **weekly:** zusätzlich Docker Desktop, Open WebUI per GitOps (DB-Backup → Commit + Push von `charts/ollama/values.yaml` → ArgoCD rollt aus → Versionscheck → bei Fehler `git revert` + Push), mlx-lm (nur wenn KI-Stack aus; Test-Stack + `test_router.py --live`, sonst zurück), MemPalace (jede Woche Backup bei kurz gestopptem Dienst; Update → Dienst/Integrität/Suche prüfen, sonst Version **und** Palast zurück), ArgoCD/ingress-nginx: Patches immer, **Neben-/Hauptversionen automatisch, wenn der Scout grünes Licht gibt**, sonst Vormerkung für `ops approve` (Rollback auf alte Version bei Fehler). Jede Änderung → `ops/state/changes.jsonl`. Agenten-Commits: `chore: … (Ops-Agent)`. |
| Scout | `agents/scout.py` | Release Notes zwischen installiert und neuest (bei Sprüngen: die `.0`-Releases jeder Nebenversion + Patches der Zielversion) → Sicherheitsupdate? Breaking Changes? **Betrifft es dieses Setup?** (abgeglichen mit genutzten Ingress-Annotations, ConfigMaps, K8s-Version). Daily-Modell, sonst Stichwortsuche; nur Modell-Bewertungen werden gecacht. |
| Reporter | `agents/reporter.py` | Markdown-Bericht `ops/reports/latest.md` + macOS-Benachrichtigung; KI-Zusammenfassung nur, wenn Daily schon läuft |

## Benutzung
```bash
python3 ops/ops.py status                     # Überblick (Alias: ops / ops-status; ops = python3 ops/ops.py)
python3 ops/ops.py report                     # ai-report: Änderungen seit dem letzten Blick + neuester Bericht
python3 ops/ops.py report --changes           # Änderungshistorie (--days N)
python3 ops/ops.py approve                    # vorgemerkte große Updates ansehen, mit y/n freigeben (--yes: alle)
python3 ops/ops.py health                     # Zustand + Updates prüfen
python3 ops/ops.py patch --daily              # was täglich automatisch läuft
python3 ops/ops.py patch --weekly --dry-run   # zeigen, was sonntags passieren würde
python3 ops/test_ops.py                       # Tests
./ops/install-launchd.sh                      # Zeitpläne installieren (--remove zum Entfernen)
```
Optionen: `--no-ai` (ohne Modell), `--quiet` (ohne Benachrichtigung). Exit-Code 0 ok, 1 Warnung, 2 Fehler, 3 abgestürzt (dann trotzdem ein Crash-Bericht als `latest.md` + Benachrichtigung).

## Verpasste Läufe
launchd startet die Läufe zum Termin **und bei jeder Anmeldung**, jeweils mit `--auto`: gelaufen wird nur, wenn
der letzte Lauf länger her ist als 12 h (täglich) bzw. 5 Tage (wöchentlich). So werden Läufe nachgeholt, die
ausfielen, weil der Mac **ausgeschaltet** war (launchd holt nur verpasste Termine aus dem *Ruhezustand* nach) —
ohne Doppelläufe (Anmeldung 9:00 → Lauf; Termin 9:30 → übersprungen). Nach der Anmeldung wartet der Lauf bis zu
3 min auf Docker. `ai-start` muss dafür nicht laufen.

## Große Updates: automatisch, Mensch nur bei Bedarf
Neben-/Hauptversionen von ArgoCD und ingress-nginx spielt der Patch-Agent sonntags **automatisch** ein, wenn das
Daily-Modell die Release Notes gelesen hat und keine Änderung **dieses Setup** betrifft (läuft das Modell nicht, wird
es dafür kurz gestartet). Sonst — oder wenn ein automatischer Versuch zurückgerollt werden musste — wird das Update
vorgemerkt: Hinweis in Bericht, Benachrichtigung, `ops-status` und `ai-report`; `ops approve` zeigt die Begründung
und fragt y/n. Auch freigegebene Updates laufen mit Rollback auf die alte Version.

Nachvollziehbarkeit: jede eingespielte, zurückgerollte oder gescheiterte Änderung steht mit Auslöser
(automatisch / freigegeben) und Scout-Einschätzung in `ops/state/changes.jsonl` → `ai-report --changes`.

Grenzen des Rollbacks: Manifeste werden zurückgespielt, aber CRD-Änderungen und neu hinzugekommene Objekte bleiben;
die Prüfung danach erkennt "läuft nicht", nicht subtil geändertes Verhalten. Open WebUI rollt per `git revert` zurück, die
DB-Migration einer Hauptversion aber nicht (dafür liegt das DB-Backup in `~/Backups`).

## Bewusst NICHT automatisch
- macOS-Updates, Kubernetes selbst (Docker Desktop bringt es mit)
- mlx-lm, solange der KI-Stack läuft (Update beim nächsten Lauf)

## Getestet
03.12.2026: GitOps-Übernahme (ArgoCD synchron, kein Pod-Neustart); Commit/Push/Revert-Pfad mit Tests gegen ein
Wegwerf-Repo — ein echtes Open-WebUI-Update über ArgoCD steht noch aus (nächste neue Version, sonntags).

02.12.2026: Update **und** Rollback für Open WebUI, mlx-lm und ingress-nginx (ArgoCD nutzt denselben Pfad);
echter Lauf ArgoCD 3.3.8→3.3.19, ingress-nginx 1.12.0→1.12.8; Lauf unter launchd.

Logs: `~/Library/Logs/ops-daily.log`, `ops-weekly.log`. Backups: `~/Backups/webui-*.db`, `~/Backups/mempalace-*.tar.gz` (je letzte 5).
Zustand: `ops/state/` (Neustart-Zähler, Scout-Cache, Freigaben `pending.json`, Änderungsprotokoll `changes.jsonl`, Lock). Berichte und Zustand sind nicht im Git.
