#!/usr/bin/env python3
"""Tests for the ai CLI (scripts/ai.py) — no tools are started.

The registry is the single source for overview, help and tab completion. These tests hold it to the truth:
the tools' real argument parsers, the files it points to, dotfiles/.zshrc and the completion file.
    python3 scripts/test_ai_cli.py
"""
import argparse
import contextlib
import io
import os
import shlex
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "ops"))
import ai  # noqa: E402


def parser_tree(p: argparse.ArgumentParser) -> tuple[set[str], dict[str, set[str]]]:
    """(long options of p, {subcommand: its long options}) — straight from a real argparse parser."""
    def longs(q):
        return {o for a in q._actions for o in a.option_strings if o.startswith("--") and o != "--help"
                and a.help != argparse.SUPPRESS}
    subs = {}
    for a in p._actions:
        if isinstance(a, argparse._SubParsersAction):
            subs = {name: longs(sp) for name, sp in a.choices.items()}
    return longs(p), subs


def registry_tree(cmd: ai.Command) -> tuple[set[str], dict[str, set[str]]]:
    return {f for f, _ in cmd.options}, {s.name: {f for f, _ in s.options} for s in cmd.subs}


class TestRegistryMatchesTools(unittest.TestCase):
    """Overview, help and completion only tell the truth if the registry equals the real parsers."""

    def assert_same(self, cmd_name, parser):
        real_opts, real_subs = parser_tree(parser)
        reg_opts, reg_subs = registry_tree(ai.COMMANDS[cmd_name])
        self.assertEqual(reg_opts, real_opts, f"ai {cmd_name}: Optionen weichen ab")
        self.assertEqual(reg_subs, real_subs, f"ai {cmd_name}: Unterbefehle/Optionen weichen ab")

    def test_ops(self):
        from ops import build_parser
        self.assert_same("ops", build_parser())

    def test_memory(self):
        import memory_cli
        self.assert_same("memory", memory_cli.build_parser())

    def test_stats(self):
        import ai_stats
        self.assert_same("stats", ai_stats.build_parser())

    def test_chat(self):
        import chat
        self.assert_same("chat", chat.build_parser())

    def test_every_target_exists(self):
        targets = [c.run for c in ai.REGISTRY if c.run] + [s.run for c in ai.REGISTRY for s in c.subs
                                                           if isinstance(s.run, tuple)]
        for t in targets:
            path = Path(t[1] if t[0] == ai.PY else t[0])
            with self.subTest(path=path):
                self.assertTrue(path.is_file(), path)
                if path.suffix == ".sh":
                    self.assertTrue(os.access(path, os.X_OK), f"{path} nicht ausführbar")

    def test_examples_are_valid_calls(self):
        from ops import build_parser
        for c in ai.REGISTRY:
            for example, _ in c.examples:
                words = shlex.split(example)
                with self.subTest(example=example):
                    self.assertEqual(words[:2], ["ai", c.name])
                    kind, _target, _ = ai.plan(words[1:])
                    self.assertNotEqual(kind, "error")
                    if c.name == "ops":
                        with contextlib.redirect_stderr(io.StringIO()):
                            build_parser().parse_args(words[2:])


class TestDispatch(unittest.TestCase):
    def plan(self, line):
        return ai.plan(shlex.split(line))

    def test_pass_through_keeps_arguments(self):
        kind, argv, _ = self.plan("ops rotate --dry-run")
        self.assertEqual((kind, argv[1:]), ("run", [str(REPO / "ops/ops.py"), "rotate", "--dry-run"]))
        _, argv, _ = self.plan('memory search "zwei Wörter"')
        self.assertEqual(argv[-2:], ["search", "zwei Wörter"])

    def test_subcommand_with_own_target(self):
        _, argv, _ = self.plan("models mlx")
        self.assertEqual(argv, [str(REPO / "scripts/ai-qwen.sh")])
        _, argv, _ = self.plan("secrets setup")
        self.assertEqual(argv, [str(REPO / "scripts/sops-setup.sh")])

    def test_builtin_subcommand(self):
        kind, fn, args = self.plan("secrets show gateway-key")
        self.assertEqual((kind, fn, args), ("call", ai.secrets_show, ["gateway-key"]))

    def test_unknown_command_suggests(self):
        kind, _, msg = self.plan("opps")
        self.assertEqual(kind, "error")
        self.assertIn("meintest du ops?", msg[0])

    def test_unknown_subcommand_of_wrapper_suggests(self):
        kind, _, msg = self.plan("models mxl")
        self.assertEqual(kind, "error")
        self.assertIn("meintest du mlx?", msg[0])

    def test_command_without_target_shows_its_help(self):
        kind, fn, _ = self.plan("update")
        self.assertEqual(kind, "call")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fn([])
        self.assertIn("openwebui", out.getvalue())


class TestHelp(unittest.TestCase):
    def test_overview_shows_subcommands(self):
        text = ai.overview(color=False)
        for c in ai.REGISTRY:
            self.assertIn(f"  {c.name}", text)
            if c.subs:
                self.assertIn(" · ".join(s.name for s in c.subs), text)

    def test_help_for_every_command_and_subcommand(self):
        for c in ai.REGISTRY:
            self.assertTrue(ai.help_command(c, color=False).startswith(f"ai {c.name} — "))
            for s in c.subs:
                with self.subTest(cmd=c.name, sub=s.name):
                    self.assertTrue(ai.help_sub(c, s, color=False).startswith(f"ai {c.name} {s.name} — "))

    def test_old_names_are_mentioned(self):
        self.assertIn("ai-report", ai.help_command(ai.COMMANDS["ops"], color=False))


class TestCompletion(unittest.TestCase):
    def words(self, *ctx):
        return [line.split(":", 1)[0].replace("\\", "") for line in ai.complete([*ctx, ""])]

    def test_levels(self):
        self.assertIn("ops", self.words())
        self.assertIn("help", self.words())
        self.assertEqual(self.words("ops"), [s.name for s in ai.COMMANDS["ops"].subs])
        self.assertEqual(self.words("ops", "rotate"), ["--dry-run", "--no-ai", "--quiet"])
        self.assertEqual(self.words("help", "memory"), [s.name for s in ai.COMMANDS["memory"].subs])
        self.assertIn("gateway-key", self.words("secrets", "show"))

    def test_used_options_are_not_offered_again(self):
        self.assertNotIn("--dry-run", self.words("ops", "rotate", "--dry-run"))

    def test_every_line_has_a_description(self):
        for ctx in ((), ("ops",), ("memory",), ("ops", "patch")):
            for line in ai.complete([*ctx, ""]):
                with self.subTest(ctx=ctx, line=line):
                    self.assertRegex(line, r"^[^:]+(?<!\\):.+")

    def test_completion_file_is_generated(self):
        self.assertEqual((HERE / "completion/ai.zsh").read_text(), ai.ZSH,
                         "neu erzeugen: python3 scripts/ai.py completion zsh > scripts/completion/ai.zsh")


class TestShellSetup(unittest.TestCase):
    def test_dotfiles_carry_the_generated_lines(self):
        dotfile = (REPO / "dotfiles/.zshrc").read_text().splitlines()
        for line in ai.shell_lines().splitlines():
            self.assertIn(line, dotfile, "dotfiles/.zshrc: Zeilen aus 'ai __aliases' übernehmen")

    def test_every_old_name_leads_to_a_valid_call(self):
        for old, new in ai.ALIASES.items():
            words = shlex.split(new)
            with self.subTest(old=old):
                self.assertEqual(words[0], "ai")
                if words[1] not in ("help",):
                    self.assertNotEqual(ai.plan(words[1:])[0], "error", new)

    def test_completion_comes_after_compinit_in_dotfiles(self):
        lines = (REPO / "dotfiles/.zshrc").read_text().splitlines()
        compinit = max(i for i, line in enumerate(lines) if "compinit" in line and not line.startswith("#"))
        source = next(i for i, line in enumerate(lines) if "completion/ai.zsh" in line)
        self.assertGreater(source, compinit)


if __name__ == "__main__":
    unittest.main(verbosity=1)
