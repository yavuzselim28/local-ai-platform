#!/usr/bin/env python3
"""Entry point for the Qwen router (logic in the scripts/qwen/ package, see qwen/server.py).

Start: python3 scripts/qwen_router.py [--port 8083] [--host ADDR ...]   (started automatically by ai-qwen-mlx / ai-start)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qwen.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
