#!/usr/bin/env python3
"""Tests for the shell scripts and free_ports.py: which cluster they touch and which processes they stop.

The scripts run in a throwaway copy of the repo; kubectl, sudo, curl, … are stubs that only write down their call.
python3 scripts/test_shell_scripts.py"""
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import free_ports                            # noqa: E402

for _name in [n for n in os.environ if n.startswith("GIT_")]:   # set in git hooks: would point the throwaway repo at this one
    del os.environ[_name]

STUB = """#!/bin/bash
printf '%s' "$(basename "$0")" >> "$CALLS"; printf ' %s' "$@" >> "$CALLS"; echo " [KUBECONFIG=$KUBECONFIG]" >> "$CALLS"
"""
STUBS = {
    "kubectl": 'case "$*" in *readyReplicas*) echo 1;; *sync.revision*) echo "$(git -C "$CHECKOUT" rev-parse HEAD) Synced Healthy";;'
               ' *"get deploy searxng"*) exit 1;; *"get secret"*) exit 1;; esac',
    "curl": 'case "$*" in *api.github.com*) echo \'{"tag_name": "v9.9.9"}\';; */api/version*) echo \'{"version": "9.9.9"}\';;'
            ' */health*) echo \'{"daily": true, "memory": true}\';; esac',
    "sudo": 'while [ "${1#-}" != "$1" ]; do shift; done; case "$1" in sysctl|ifconfig|pkill) ;; *) exec "$@";; esac',
    "timeout": 'shift; exec "$@"', "ifconfig": "echo 10.254.254.254", "openssl": "echo secret",
    "docker": "", "open": "", "launchctl": "", "pkill": "", "sleep": "",
}
TARGET = ["--kubeconfig", "/cluster/kubeconfig", "--context", "kind-x"]


class TestClusterOfTheCheckout(unittest.TestCase):
    """Whatever kubectl context is active: only the cluster and port of environment.json."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.bin, self.calls = self.root / "repo", self.root / "bin", self.root / "calls"
        files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "scripts", "ops", "k8s", "charts"],
                               cwd=REPO, check=True, capture_output=True, text=True).stdout.splitlines()
        for name in files:
            if (REPO / name).is_file():
                (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO / name, self.repo / name)
        (self.repo / "scripts/ai-qwen.sh").write_text("#!/bin/bash\necho models >> \"$CALLS\"\n")
        (self.repo / "scripts/ai_remote.py").write_text("")            # would ask the real Tailscale
        (self.repo / ".gitignore").write_text("environment.json\n__pycache__/\nstate/\n")
        self.bin.mkdir()
        for name, body in STUBS.items():
            (self.bin / name).write_text(STUB + body + "\n")
            (self.bin / name).chmod(0o755)
        self.settings({"name": "x", "context": "kind-x", "kubeconfig": "/cluster/kubeconfig", "webui_port": 3999, "host": False})
        self.calls.touch()

    def settings(self, env):
        (self.repo / "environment.json").write_text(env if isinstance(env, str) else json.dumps(env))

    def script(self, name):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "CALLS": str(self.calls), "CHECKOUT": str(self.repo),
               "KUBECONFIG": "/user/config", "HOME": str(self.root)}
        p = subprocess.run(["bash", str(self.repo / "scripts" / name)], env=env, capture_output=True, text=True, timeout=60)
        return p, self.calls.read_text().splitlines()

    def assert_only_target(self, calls, at_least):
        kubectl = [c.split() for c in calls if c.startswith("kubectl ")]
        self.assertGreaterEqual(len(kubectl), at_least, calls)
        for c in kubectl:
            self.assertEqual(c[1:5], TARGET, c)
        for c in calls:
            if c.startswith("curl ") and "http://localhost" in c:
                self.assertIn("http://localhost:3999", c)

    def git(self, *cmd, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *cmd], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def with_remote(self):
        self.git("init", "-q", "--bare", "-b", "main", str(self.root / "remote.git"), cwd=self.root)
        self.git("init", "-q", "-b", "main")
        for k, v in (("user.name", "t"), ("user.email", "t@example.org"), ("commit.gpgsign", "false")):
            self.git("config", k, v)
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        self.git("push", "-q", "-u", "origin", "main")

    def test_ai_start(self):
        p, calls = self.script("ai-start.sh")
        self.assertIn("operational", p.stdout, p.stderr)
        self.assertIn("http://localhost:3999", p.stdout)
        self.assert_only_target(calls, 6)
        self.assertTrue([c for c in calls if " apply -f " in c and "searxng.yaml" in c])

    def test_chat_local_also_with_sudo(self):
        p, calls = self.script("start.sh")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_only_target(calls, 4)
        forward = [c for c in calls if c.startswith("kubectl ") and "port-forward" in c]
        self.assertEqual(len(forward), 1)
        self.assertIn("[KUBECONFIG=/user/config]", forward[0])     # root would otherwise look into its own home
        self.assertTrue([c for c in calls if c.startswith("sudo env KUBECONFIG=/user/config kubectl")])

    def test_update_openwebui(self):
        self.with_remote()
        p, calls = self.script("update-openwebui.sh")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_only_target(calls, 2)
        self.assertIn("open-webui:9.9.9", self.git("show", "main:charts/open-webui/values.yaml", cwd=self.root / "remote.git"))

    def test_update_openwebui_has_the_checks_of_the_agent(self):
        self.with_remote()
        before = self.git("ls-remote", "origin")
        self.git("checkout", "-q", "-b", "feature/x")
        p, calls = self.script("update-openwebui.sh")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("feature/x", p.stderr)
        self.git("checkout", "-q", "main")
        values = self.repo / "charts/open-webui/values.yaml"
        values.write_text(values.read_text() + "# mine\n")
        self.git("add", "-A")
        p, calls = self.script("update-openwebui.sh")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual((self.git("ls-remote", "origin"), self.git("diff", "--cached", "--name-only")),
                         (before, "charts/open-webui/values.yaml"))
        self.assertFalse([c for c in calls if c.startswith("kubectl")])

    def test_broken_settings_stop_before_the_first_change(self):
        for text in ("{", '{"context": "kind-x"}', '{"name": "x", "context": "kind-x", "webui_port": "abc"}',
                     '{"name": "x", "context": ""}'):
            self.settings(text)
            for name in ("ai-start.sh", "start.sh", "update-openwebui.sh"):
                with self.subTest(name, text=text):
                    p, calls = self.script(name)
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn("environment.json", p.stderr)
                    self.assertEqual(calls, [])

    def test_no_script_calls_kubectl_directly(self):
        """scripts/*.sh use "${KUBECTL[@]}" (cluster.sh); sops-setup.sh wraps kubectl itself."""
        for path in (REPO / "scripts").glob("*.sh"):
            if path.name == "sops-setup.sh":
                continue
            for line in path.read_text().splitlines():
                if not line.lstrip().startswith("#") and "KUBECTL=(" not in line:
                    self.assertNotRegex(line, r"(^|[\s(!])kubectl\s", path.name)


SERVER = """import signal, socket, sys, time
if "stubborn" in sys.argv: signal.signal(signal.SIGTERM, signal.SIG_IGN)
s = socket.create_server(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])))
print("up", flush=True)
time.sleep(60)
"""


class TestFreePorts(unittest.TestCase):
    """Real processes on free ports; the test itself is the connected client that must survive."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.signals = []
        real = os.kill
        self.patch(free_ports.os, "kill", lambda pid, sig: (self.signals.append((pid, sig)), real(pid, sig))[1])
        self.ports = {n: self.free_port() for n in ("daily", "coder")}
        self.patch(free_ports, "SERVICES", {n: (p, free_ports._server("mlx_lm.server", p)) for n, p in self.ports.items()})

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    @staticmethod
    def free_port():
        with contextlib.closing(socket.create_server(("127.0.0.1", 0))) as s:
            return s.getsockname()[1]

    def server(self, name, program="mlx_lm.server", *extra):
        path = self.dir / program
        path.write_text(SERVER)
        p = subprocess.Popen([sys.executable, str(path), "--port", str(self.ports[name]), *extra], stdout=subprocess.PIPE)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close()))
        p.stdout.readline()
        # collected as soon as it ends, like a server started from another terminal (a zombie would still be listed)
        import threading
        threading.Thread(target=p.wait, daemon=True).start()
        return p

    def test_only_the_listener_is_stopped_not_its_clients(self):
        p = self.server("daily")
        with contextlib.closing(socket.create_connection(("127.0.0.1", self.ports["daily"]))):
            self.assertEqual(free_ports.free(["daily", "coder"]), [])
        self.assertEqual(self.signals, [(p.pid, signal.SIGTERM)])

    def test_foreign_program_is_reported_and_nothing_stopped(self):
        own, other = self.server("daily"), self.server("coder", "something_else.py")
        problems = free_ports.free(["daily", "coder"])
        self.assertEqual(len(problems), 1)
        self.assertIn(str(other.pid), problems[0])
        self.assertEqual((self.signals, own.poll(), other.poll()), ([], None, None))

    def test_server_of_another_user_is_foreign(self):
        p = self.server("daily")
        self.patch(free_ports.os, "getuid", lambda: 12345)
        self.assertEqual(len(free_ports.free(["daily"])), 1)
        self.assertEqual((self.signals, p.poll()), ([], None))

    def test_reused_pid_gets_no_signal(self):
        import dataclasses
        self.server("daily")
        real, seen = free_ports.describe, []

        def describe(pid):      # from the second look on, another process has this PID
            p = real(pid)
            seen.append(pid)
            return dataclasses.replace(p, started="Fri Jan  1 00:00:00 2027") if len(seen) > 1 else p
        self.patch(free_ports, "describe", describe)
        self.assertEqual(len(free_ports.free(["daily"])), 1)       # port still in use: reported
        self.assertEqual(self.signals, [])

    def test_kill_only_after_the_regular_end_failed(self):
        p = self.server("daily", "mlx_lm.server", "stubborn")
        t0 = time.monotonic()
        self.assertEqual(free_ports.free(["daily"], term_s=0.5), [])
        self.assertGreaterEqual(time.monotonic() - t0, 0.5)
        self.assertEqual(self.signals, [(p.pid, signal.SIGTERM), (p.pid, signal.SIGKILL)])

    def test_patterns_match_the_real_command_lines(self):
        import importlib
        from gateway import config
        services = importlib.reload(free_ports).SERVICES
        commands = {n: "/opt/x/Python -E " + " ".join(config.server_cmd(config.TARGETS[n])) for n in ("daily", "coder", "vision")}
        commands["gateway"] = "/opt/x/Python /some/checkout/scripts/ai_gateway.py"
        commands["vllm"] = "/x/venv/bin/python3.13 /x/venv/bin/vllm-swift serve mlx-community/Qwen3.8-27B-4bit"
        for name, (_, pattern) in services.items():
            for other, command in commands.items():
                with self.subTest(service=name, command=other):
                    (self.assertRegex if name == other else self.assertNotRegex)(command, pattern)

    def test_scripts_stop_nothing_by_port_alone(self):
        for name in ("ai-qwen.sh", "ai-qwen-vllm.sh"):
            text = (REPO / "scripts" / name).read_text()
            self.assertNotIn("lsof", text)
            self.assertRegex(text, r"free_ports\.py.*\|\| exit 1")


if __name__ == "__main__":
    unittest.main(verbosity=1)
