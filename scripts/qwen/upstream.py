"""Erreichbarkeit der lokalen Modell-Server."""
from __future__ import annotations

import http.client
import json

from .config import MODEL_HOST, TARGETS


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


def vision_ready(port: int, timeout: float = 2.0) -> bool:
    """mlx_vlm.server beantwortet /v1/models schon, bevor das Modell geladen ist (→ 503) — erst /health zählt."""
    try:
        conn = http.client.HTTPConnection(MODEL_HOST, port, timeout=timeout)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            return resp.status == 200 and json.loads(resp.read() or b"{}").get("model_ready") is True
        finally:
            conn.close()
    except (OSError, ValueError):
        return False


def target_up(target: str) -> bool:
    port = TARGETS[target].port
    return vision_ready(port) if target == "vision" else is_up(port)
