"""API keys the gateway accepts (config.gateway_key*). Standard library only.

The key file holds one key per line; the first is the current one (what local clients send), further lines are
also accepted. That lets a rotation switch keys without downtime (ops/agents/rotate.py): new + old are valid
while Open WebUI moves over, then only the new one. The file is re-read when it changes, so no restart is needed.
No file (or an empty one) means no key is demanded — only for a single-user box, see README. A file that is there but
cannot be read is something else: without a known key nobody gets in until it is readable again.
"""
from __future__ import annotations

import hmac
import logging
import os
import threading
import time

from i18n import tr

log = logging.getLogger("gateway.auth")


def parse_keys(text: str) -> tuple[str, ...]:
    """Keys from the file content: one per line, blank lines and # comments ignored, order kept."""
    return tuple(line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


PROOF_S = 30


def proof(key: str, at: float) -> str:
    """Shows for half a minute that the sender knows the key, without giving it away: for ai dashboard, which asks all the time,
    whoever may be listening on the port of the gateway."""
    return f"{int(at)}.{hmac.new(key.encode(), f'dashboard {int(at)}'.encode(), 'sha256').hexdigest()}"


class KeyRing:
    """Valid keys, either fixed (static, e.g. QWEN_GATEWAY_KEY) or from a file that is re-read on change."""

    def __init__(self, path: str | None = None, static: tuple[str, ...] = ()):
        self.path, self.static = path, tuple(k for k in static if k)
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None   # (mtime_ns, size) of the file content in _keys
        self._keys: tuple[str, ...] = ()
        self._locked = False      # file unreadable and no key known: refuse everybody

    def keys(self) -> tuple[str, ...]:
        if self.static or not self.path:
            return self.static
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            stamp = None
        except OSError as e:
            return self._unreadable(e)
        else:
            stamp = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if stamp != self._stamp:
                if stamp is None:
                    keys: tuple[str, ...] = ()
                else:
                    try:
                        with open(self.path) as f:
                            keys = parse_keys(f.read())
                    except (OSError, UnicodeDecodeError) as e:
                        return self._unreadable(e)
                if keys != self._keys:
                    log.info(tr("Gateway keys reloaded: %d valid%s"), len(keys),
                             "" if keys else tr(" — gateway without a key"))
                self._stamp, self._keys = stamp, keys
            self._locked = False
            return self._keys

    def _unreadable(self, e: Exception) -> tuple[str, ...]:
        """Keep the last known keys rather than opening up."""
        self._locked = not self._keys
        log.warning(tr("Key file not readable (%s) — %s"), e,
                    tr("no key known, access blocked") if self._locked else tr("keeping the keys so far"))
        return self._keys

    @property
    def required(self) -> bool:
        return bool(self.keys()) or self._locked

    def proven(self, given: str) -> bool:
        """proof() of a valid key. Without keys nothing is proven."""
        at = given.partition(".")[0]
        if not (at.isascii() and at.isdigit() and len(at) < 12 and abs(time.time() - int(at)) <= PROOF_S):
            return False
        return any([hmac.compare_digest(given.encode(), proof(k, int(at)).encode()) for k in self.keys()])

    def valid(self, given: str) -> bool:
        """Constant-time comparison against every valid key (no early exit that leaks which one matched)."""
        given_b = given.encode()
        return any([hmac.compare_digest(given_b, k.encode()) for k in self.keys()])
