#!/usr/bin/env python3
"""Einstiegspunkt für den Qwen-Router (Logik im Paket scripts/qwen/, siehe qwen/server.py).

Start: python3 scripts/qwen_router.py [--port 8083] [--host ADDR ...]   (automatisch über ai-qwen-mlx / ai-start)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qwen.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
