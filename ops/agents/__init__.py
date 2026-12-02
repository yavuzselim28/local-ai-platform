"""Ops-Agenten: jeder mit genau einer Aufgabe.

  health    — prüft den Zustand (Cluster, Speicher, Modelle, Repo) und welche Updates anstehen
  reporter  — fasst Ergebnisse für Menschen zusammen (lokales Modell, mit Fallback ohne KI)
  patch     — spielt Updates ein, mit Backup, Tests und Rollback            (Schritt 2)
  scout     — liest Changelogs und warnt vor Breaking Changes (lokales Modell) (Schritt 3)
"""
