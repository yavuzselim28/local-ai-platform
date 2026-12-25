"""Session detection with synthetic metadata, no real sessions required."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arcade_sessions import claude_sessions, codex_sessions, observe, processes, tools


class TestSessions(unittest.TestCase):
    def test_only_live_interactive_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            table = {i: (1, "claude") for i in (*range(10, 15), 16)}
            for pid, status in enumerate(("busy", "idle", "waiting", "busy", "busy", "busy", "unknown"), 10):
                data = {"pid": pid, "kind": "interactive" if pid != 14 else "other", "status": status, "name": "private"}
                (root / f"{pid}.json").write_text(json.dumps(data))
            (root / "13.json").write_text("{")
            self.assertEqual(claude_sessions(root, table), {"count": 4, "busy": 1, "idle": 1, "waiting": 1, "tools": []})
            self.assertEqual(claude_sessions(root, {})["count"], 0)

    def test_codex_uses_only_open_files_and_never_reads_them(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lines = ["p35"]
            for i, stamp in enumerate((99, 70, 95)):
                path = root / f"rollout-{i}.jsonl"
                path.touch()
                os.utime(path, (stamp, stamp))
                if i < 2:
                    lines.extend([f"n{path}"] * 2)
            lines.extend(["p88", f"n{path}"])
            with patch.object(Path, "open", side_effect=AssertionError), patch("builtins.open", side_effect=AssertionError), patch("os.open", side_effect=AssertionError):
                self.assertEqual(codex_sessions(root, {35: (1, "codex")}, lines, 100),
                                 {"count": 2, "recent": 1, "tools": []})

    def test_tools_are_scoped_and_redacted(self):
        table, _ = processes(["7 1 claude claude", "8 7 zsh zsh", "9 8 git git diff private", "12 1 helm helm lint",
                              "13 7 private private", "16 17 ruff ruff", "17 16 zsh zsh"])
        self.assertEqual(tools(table, {7}), ["git"])

    def test_missing_process_permissions(self):
        with patch("arcade_sessions.subprocess.check_output", side_effect=PermissionError):
            self.assertEqual(observe(), ({}, None))


if __name__ == "__main__":
    unittest.main()
