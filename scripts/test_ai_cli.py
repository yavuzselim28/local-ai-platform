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
import re
import shlex
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "ops"))
os.environ["AI_LANG"] = "en"   # independent of the user's saved language; i18n tests set their own
import ai  # noqa: E402
import i18n  # noqa: E402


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

    def test_dashboard(self):
        import arcade
        self.assert_same("dashboard", arcade.build_parser())

    def test_grafana(self):
        import ai_grafana
        self.assert_same("grafana", ai_grafana.build_parser())

    def test_meeting(self):
        import meeting
        self.assert_same("meeting", meeting.build_parser())

    def test_quality(self):
        from agents.quality import build_parser
        self.assert_same("quality", build_parser())

    def test_eval(self):
        from agents.evaluation import build_parser
        self.assert_same("eval", build_parser())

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
        self.assertIn("did you mean ops?", msg[0])

    def test_unknown_subcommand_of_wrapper_suggests(self):
        kind, _, msg = self.plan("models mxl")
        self.assertEqual(kind, "error")
        self.assertIn("did you mean mlx?", msg[0])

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


SOURCES = [p for d in ("scripts", "ops", "memory") for p in (REPO / d).rglob("*") if p.suffix in (".py", ".sh") and not p.name.startswith("test_")]
SHELL_TEXT = re.compile(r'''\b(?:t|stop) "((?:[^"\\]|\\.)*)"|tr\("((?:[^"\\]|\\.)*)"''')


def marked_texts() -> list[str]:
    """Every literal in _("…"), tr("…") or N_("…") in the translated files — the same rule gettext's xgettext uses."""
    import ast
    seen: list[str] = []
    for f in SOURCES:
        text = f.read_text()
        if f.suffix == ".sh":
            if "i18n.sh" in text and f.name != "i18n.sh":
                code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
                seen += [t for a, b in SHELL_TEXT.findall(code) if (t := (a or b).replace('\\"', '"')) not in seen and t != "$@"]
            continue
        for node in ast.walk(ast.parse(text)):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("_", "N_", "tr") and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                if node.args[0].value not in seen:
                    seen.append(node.args[0].value)
    import arcade
    return seen + [t for t in dict.fromkeys(arcade.page_texts(arcade.HTML.read_text())) if t not in seen]


class TestI18n(unittest.TestCase):
    """English in the code, German in scripts/locale/de.json — complete, current and with the same placeholders."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {k: os.environ.get(k) for k in ("AI_LANG", "XDG_CONFIG_HOME")}
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name
        os.environ.pop("AI_LANG", None)

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def test_catalog_is_complete_and_current(self):
        de, texts = i18n.catalog("de"), marked_texts()
        self.assertGreater(len(texts), 100)
        self.assertEqual([t for t in texts if t not in de], [], "fehlt in scripts/locale/de.json")
        self.assertEqual([t for t in de if t not in texts], [], "veraltet in scripts/locale/de.json")

    def test_placeholders_match(self):
        import string
        fields = lambda s: sorted(f for _l, f, _s, _c in string.Formatter().parse(s) if f)  # noqa: E731
        for en, de in i18n.catalog("de").items():
            with self.subTest(text=en[:40]):
                self.assertEqual(fields(en), fields(de))
                percent = lambda s: re.findall(r"%[-.\d]*[sdfg]", s)  # noqa: E731
                self.assertEqual(percent(en), percent(de))      # logging fills them in by position

    def test_every_call_fills_in_exactly_its_placeholders(self):
        import ast
        import string
        for f in SOURCES:
            if f.suffix != ".py":
                continue
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "tr" and node.args and isinstance(node.args[0], ast.Constant):
                    given = {k.arg for k in node.keywords}
                    wanted = {n for _l, n, _s, _c in string.Formatter().parse(node.args[0].value) if n} if given else set()
                    with self.subTest(file=f.name, line=node.lineno):
                        self.assertEqual(given, wanted)
                        self.assertTrue(given or not re.search(r"\{[a-z_0-9]+[}:!]", node.args[0].value), "placeholder without a value")

    def test_shell_calls_fill_in_exactly_their_placeholders(self):
        call = re.compile(r'''\b(?:t|stop) "((?:[^"\\]|\\.)*)"((?: \w+=(?:"(?:[^"\\]|\\.)*"|\S+))*)''')
        seen = 0
        for f in SOURCES:
            text = f.read_text()
            if f.suffix != ".sh" or "i18n.sh" not in text or f.name == "i18n.sh":
                continue
            for said, args in call.findall("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))):
                seen += bool(args)
                with self.subTest(file=f.name, text=said):
                    self.assertEqual(set(re.findall(r"\{(\w+)\}", said)), set(re.findall(r' (\w+)=', args)) if args else set())
        self.assertGreater(seen, 5)

    def test_language_choice(self):
        self.assertEqual(i18n.lang(), "en", "Standard ist Englisch")
        i18n.set_lang("de")
        self.assertEqual(i18n.lang(), "de", "gespeicherte Einstellung")
        os.environ["AI_LANG"] = "en"
        self.assertEqual(i18n.lang(), "en", "AI_LANG geht vor")
        os.environ["AI_LANG"] = "fr"
        self.assertEqual(i18n.lang(), "de", "unbekannte Sprache → Einstellung")

    def test_config_command_saves_language(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ai.main(["config", "lang", "de"]), 0)
        self.assertEqual(i18n.lang(), "de")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ai.main(["config", "lang", "xx"]), 2)

    def test_every_help_renders_in_both_languages(self):
        for code in i18n.LANGS:
            os.environ["AI_LANG"] = code
            texts = [ai.overview(color=False)] + [ai.help_command(c, color=False) for c in ai.REGISTRY] + \
                    [ai.help_sub(c, s, color=False) for c in ai.REGISTRY for s in c.subs]
            from ops import build_parser
            texts.append(build_parser().format_help())
            with self.subTest(lang=code):
                self.assertTrue(all(texts))
        self.assertIn("Unterbefehle", ai.help_command(ai.COMMANDS["ops"], color=False))
        self.assertIn("Aufruf: ai ops", build_parser().format_help())


class TestUpdateChannel(unittest.TestCase):
    def test_default_saved_and_override(self):
        import tempfile
        import settings
        saved = {k: os.environ.pop(k, None) for k in ("XDG_CONFIG_HOME", "AI_UPDATES")}
        try:
            with tempfile.TemporaryDirectory() as d:
                os.environ["XDG_CONFIG_HOME"] = d
                self.assertEqual(settings.updates(), "latest")
                i18n.set_lang("de")
                settings.set_updates("release")
                self.assertEqual(settings.updates(), "release")
                self.assertEqual(i18n._config(), {"lang": "de", "updates": "release"})
                os.environ["AI_UPDATES"] = "latest"
                self.assertEqual(settings.updates(), "latest")
                self.assertRaises(ValueError, settings.set_updates, "x")
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class TestEnvironment(unittest.TestCase):
    def load(self, text):
        import tempfile
        import settings
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "environment.json"
            if text is not None:
                path.write_text(text)
            return settings.load_environment(path)

    def test_default_is_the_everyday_cluster_by_name(self):
        env = self.load(None)
        self.assertEqual((env.name, env.kubectl, env.webui_port, env.host), ("dev", ["--context", "docker-desktop"], 3000, True))

    def test_second_cluster(self):
        env = self.load('{"name": "x", "context": "kind-x", "kubeconfig": "/k", "updates": "release", "host": false}')
        self.assertEqual(env.kubectl, ["--kubeconfig", "/k", "--context", "kind-x"])

    def test_monitoring_is_on_or_off(self):
        self.assertFalse(self.load('{"monitoring": false}').monitored)
        for value in ("1", "0", "1.0", '"yes"', "[]", 'true, "webui_port": 65534'):
            with self.subTest(value), self.assertRaises(SystemExit):
                self.load(f'{{"monitoring": {value}}}')

    def test_daily_run_has_its_own_name_and_time(self):
        self.assertEqual((self.load(None).daily_job, self.load(None).daily_time), ("ops-daily", "09:30"))
        env = self.load('{"name": "x", "context": "kind-x", "host": false}')
        self.assertEqual((env.daily_job, env.daily_time), ("ops-daily-x", "10:30"))
        self.assertEqual(self.load('{"daily_at": "07:05"}').daily_time, "07:05")
        for text in ('{"daily_at": "7:5"}', '{"daily_at": "24:00"}', '{"name": "a b", "context": "kind-x"}'):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                self.load(text)

    def test_broken_file_never_falls_back(self):
        for text in ("{", '{"contxt": "kind-x"}', '{"context": "kind-x"}', '{"name": "dev", "context": "kind-x"}', '{"updates": "newest"}'):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                self.load(text)


class TestShellSetup(unittest.TestCase):
    def test_dotfiles_carry_the_generated_lines(self):
        dotfile = (REPO / "dotfiles/.zshrc").read_text().splitlines()
        real = ai.COMPLETION_FILE      # the reference file is the author's, with its own checkout path
        ai.COMPLETION_FILE = Path.home() / "mac-setup/scripts/completion/ai.zsh"
        try:
            lines = ai.shell_lines().splitlines()
        finally:
            ai.COMPLETION_FILE = real
        for line in lines:
            self.assertIn(line, dotfile, "dotfiles/.zshrc: Zeilen aus 'ai __aliases' übernehmen")

    def test_completion_path_follows_the_checkout(self):
        real = ai.COMPLETION_FILE
        try:
            for file, shown in ((Path.home() / "a/b/ai.zsh", "~/a/b/ai.zsh"), (Path("/opt/box/ai.zsh"), "/opt/box/ai.zsh")):
                ai.COMPLETION_FILE = file
                self.assertIn(f"source {shown} ", ai.shell_lines())
        finally:
            ai.COMPLETION_FILE = real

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
