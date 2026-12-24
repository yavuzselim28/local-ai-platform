#!/usr/bin/env python3
"""Entry point for the AI gateway (logic in the scripts/gateway/ package, see gateway/server.py).

Start: python3 scripts/ai_gateway.py [--port 8083] [--host ADDR ...]   (started automatically by ai models mlx / ai start)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
