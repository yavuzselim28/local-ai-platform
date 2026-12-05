"""Ops agents: each with exactly one job.

  health    — checks the state (cluster, storage, models, repo) and which updates are available
  reporter  — summarises results for humans (local model, with a non-AI fallback)
  patch     — applies updates, with backup, tests and rollback
  scout     — reads changelogs and warns about breaking changes (local model)
"""
