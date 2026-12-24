"""Settings beyond the language, saved with "ai config …" in ~/.config/ai/config.json (standard library only)."""
from __future__ import annotations

import os

from i18n import _config, save_config

CHANNELS = ("latest", "release")


def updates() -> str:
    """Where the daily patch run takes versions from: "latest" = newest upstream versions (default),
    "release" = newest release tag of this repo with its versions.json. AI_UPDATES overrides it for one call."""
    for value in (os.environ.get("AI_UPDATES", ""), str(_config().get("updates", ""))):
        if value.strip().lower() in CHANNELS:
            return value.strip().lower()
    return CHANNELS[0]


def set_updates(value: str) -> None:
    if value not in CHANNELS:
        raise ValueError(value)
    save_config(updates=value)
