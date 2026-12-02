"""Lokaler Qwen-Stack: Konfiguration, Routing, Router-Server und Coder-Verwaltung.

Module:
  config    — EINE Stelle für Modelle, Ports, Sampling, Startparameter, Pfade
  routing   — Routing-Regeln (daily vs. coder), reine Funktionen
  policies  — Umbau einer Anfrage vor dem Weiterleiten (Sampling, Tools, Sprachhinweis), reine Funktion
  guard     — Schleifenerkennung und sauberer Stream-Abschluss
  coder     — Coder bei Bedarf starten/entladen (Prozessverwaltung)
  stats     — Statistik-Datei (JSONL) mit Rotation
  upstream  — Erreichbarkeit der Modell-Server
  memory    — Gedächtnis über MemPalace: Erinnerungen suchen, Chats ablegen
  server    — HTTP-Router (nur Orchestrierung)
"""
