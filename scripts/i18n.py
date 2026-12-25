"""Tiny gettext-style translation for everything the user sees (standard library only).

English is the source language: texts are written in English in the code and wrapped in _("…") or tr("…") where they
are shown, or N_("…") where they are only defined (data tables) and translated later with _(). Translations
live in scripts/locale/<lang>.json as {"English text": "translated text"}; a missing entry falls back to
English. The tests (scripts/test_ai_cli.py) check that every wrapped text has a translation.

Language, first match wins:
  1. AI_LANG=de|en           for one call or a shell
  2. ai config lang de|en    saved in ~/.config/ai/config.json
  3. English
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from functools import lru_cache
from pathlib import Path

LANGS = ("en", "de")
DEFAULT = "en"
LOCALE_DIR = Path(__file__).resolve().parent / "locale"


def config_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "ai" / "config.json"


def _config() -> dict:
    try:
        return json.loads(config_file().read_text())
    except (OSError, ValueError):
        return {}


def lang() -> str:
    env = os.environ.get("AI_LANG", "").strip().lower()[:2]
    if env in LANGS:
        return env
    saved = str(_config().get("lang", "")).lower()
    return saved if saved in LANGS else DEFAULT


def set_lang(value: str) -> None:
    if value not in LANGS:
        raise ValueError(value)
    save_config(lang=value)


def save_config(**values) -> None:
    """Change single settings in config.json, keep the others."""
    cfg = {**_config(), **values}
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, path)


@lru_cache(maxsize=None)
def catalog(code: str) -> dict[str, str]:
    if code == DEFAULT:
        return {}
    try:
        return json.loads((LOCALE_DIR / f"{code}.json").read_text())
    except (OSError, ValueError):
        return {}


def _(text: str) -> str:
    """Translate text into the current language (English stays as it is)."""
    return catalog(lang()).get(text, text) if text else text


def tr(text: str, **values) -> str:
    """Like _(), and fills in the placeholders: tr("backup {name}", name=path.name)."""
    return _(text).format(**values) if values else _(text)


def moment(t: datetime | float) -> str:
    """Date and time as usual in the language of the user."""
    return tr("{t:%Y-%m-%d %H:%M}", t=t if isinstance(t, datetime) else datetime.fromtimestamp(t))


def N_(text: str) -> str:
    """Mark a text for translation without translating it now (data tables); translate with _() when shown."""
    return text


if __name__ == "__main__":      # for the shell scripts (i18n.sh): i18n.py "text {name}" name=value
    print(tr(sys.argv[1], **dict(a.split("=", 1) for a in sys.argv[2:])))
