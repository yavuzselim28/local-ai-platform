"""Statistik: eine JSON-Zeile pro Anfrage/Ereignis (Auswertung mit ai-stats), mit Größen-Rotation."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

log = logging.getLogger("qwen.stats")


class StatsWriter:
    def __init__(self, path: str, max_bytes: int):
        self.path = path
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, **fields) -> None:
        line = json.dumps({"ts": round(time.time(), 1), **fields}, ensure_ascii=False) + "\n"
        try:
            with self._lock:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                    os.replace(self.path, self.path + ".1")   # eine Generation behalten
                with open(self.path, "a") as f:
                    f.write(line)
        except OSError as e:  # Statistik darf den Router nie stören
            log.debug("Statistik nicht geschrieben: %s", e)
