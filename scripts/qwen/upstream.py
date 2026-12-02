"""Erreichbarkeit der lokalen Modell-Server."""
from __future__ import annotations

import http.client

from .config import MODEL_HOST


def is_up(port: int, timeout: float = 2.0) -> bool:
    try:
        conn = http.client.HTTPConnection(MODEL_HOST, port, timeout=timeout)
        try:
            conn.request("GET", "/v1/models")
            return conn.getresponse().status == 200
        finally:
            conn.close()
    except OSError:
        return False
