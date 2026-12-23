"""Commands of the ops CLI — shared by ops.py (argparse, help) and the ai CLI (scripts/ai.py: overview,
help, tab completion). Plain data, no imports: the ai CLI reads it on every TAB."""

# command → (one-line summary, details for "ops BEFEHL --help", options)
NO_AI = ("--no-ai", "ohne KI-Zusammenfassung im Bericht")
QUIET = ("--quiet", "ohne macOS-Benachrichtigung")
COMMANDS = {
    "status": ("Überblick: Zeitpläne, letzte Läufe, neuester Bericht",
               "Zeigt nur an, ändert nichts. Auch: ops-status, ops ohne Befehl.", []),
    "report": ("Bericht + was die Agenten seit deinem letzten Blick getan haben",
               "Beispiele:\n  ops report                       neuester Bericht\n"
               "  ops report --changes             was wurde wann warum geändert (30 Tage)\n"
               "  ops report --changes --days 7    nur die letzten 7 Tage",
               [("--changes", "Änderungshistorie statt Bericht"),
                ("--days", "Zeitraum für --changes in Tagen (Standard 30)")]),
    "health": ("Zustand + verfügbare Updates prüfen",
               "Docker/Kubernetes, Pods, Speicher, KI-Stack, Secrets, Repo, Updates — nur lesen, ändert nichts.",
               [NO_AI, QUIET, ("--no-updates", "Update-Prüfung überspringen (schneller)")]),
    "patch": ("alles aktualisieren, danach Health-Check",
              "Brew (inkl. Docker Desktop), Open WebUI, ArgoCD, ingress-nginx, mlx-lm, MemPalace und — wenn\n"
              "fällig — die Rotation des Gateway-Schlüssels. Jeder Schritt mit Rollback. Läuft täglich 9:30 von selbst.",
              [("--dry-run", "nur anzeigen, was passieren würde"), NO_AI, QUIET,
               ("--auto", "nur laufen, wenn der heutige Termin noch nicht lief (für launchd)")]),
    "approve": ("vorgemerkte große Updates ansehen und freigeben",
                "Neben-/Hauptversionen, bei denen der Scout etwas Relevantes fand, warten hier auf dein y/n.",
                [("--yes", "alle vorgemerkten Updates ohne Rückfrage einspielen"),
                 ("--dry-run", "nur anzeigen, was passieren würde"), NO_AI]),
    "rotate": ("Gateway-Schlüssel sofort tauschen, ohne Ausfall",
               "Sonst automatisch alle 90 Tage im Patch-Lauf. Bei Verdacht auf ein Leck sofort ausführen.\n"
               "Ablauf, Fehlerbilder, Notfall: docs/runbooks/secret-rotation.md",
               [("--dry-run", "nur prüfen, ob eine Rotation jetzt klappen würde"), NO_AI, QUIET]),
    "admin-key": ("Open-WebUI-Admin-Schlüssel aus der Zwischenablage hinterlegen",
                  "Den Schlüssel in Open WebUI mit dem Kopier-Symbol kopieren, dann: ops admin-key\n"
                  "Wird geprüft (Format, Open WebUI nimmt ihn an), im Schlüsselbund gespeichert, Zwischenablage geleert.\n"
                  "Ein ungültiger Wert überschreibt nie den bisherigen Schlüssel.", []),
}
