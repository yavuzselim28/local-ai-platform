"""Statistics: one JSON line per request/event (analysed with ai stats), with size-based rotation."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from i18n import tr

log = logging.getLogger("gateway.stats")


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
                    os.replace(self.path, self.path + ".1")   # keep one generation
                with open(self.path, "a") as f:
                    f.write(line)
        except OSError as e:  # statistics must never disturb the gateway
            log.debug(tr("Statistics not written: %s"), e)
