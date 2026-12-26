#!/usr/bin/env python3
"""Tests for the shell scripts and free_ports.py: which cluster they touch and which processes they stop.

The scripts run in a throwaway copy of the repo; kubectl, sudo, curl, … are stubs that only write down their call.
python3 scripts/test_shell_scripts.py"""
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["AI_LANG"] = "de"   # this way the translations are checked as well
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import free_ports                            # noqa: E402

for _name in [n for n in os.environ if n.startswith("GIT_")]:   # set in git hooks: would point the throwaway repo at this one
    del os.environ[_name]

STUB = """#!/bin/bash
printf '%s\\n' "$(basename "$0")$(printf ' %s' "$@") [KUBECONFIG=$KUBECONFIG]" >> "$CALLS"   # one write: stubs run in parallel
"""
STUBS = {
    "kubectl": 'case "$*" in *readyReplicas*) echo 1;; *sync.revision*) echo "$(git -C "$CHECKOUT" rev-parse HEAD) Synced Healthy";;'
               ' *"get daemonset kindnet"*raised-limits*) [ "$KINDNET_WHERE" != fails ] || exit 1; printf "%s" "${KINDNET_WHERE:-|kindnet-cni}";;'
               ' *"get daemonset kindnet"*) [ -z "$KINDNET_STAYS" ] && grep -q "patch daemonset kindnet" "$CALLS" &&'
               ' ! { [ -n "$KINDNET_BACK" ] && [ "$(grep -c "patch daemonset kindnet" "$CALLS")" = 2 ]; } || printf "%s" "$KINDNET";;'
               ' *"rollout status daemonset/kindnet"*) [ "$KINDNET_ROLLOUT" = fails ] && exit 1;'
               ' [ "$KINDNET_ROLLOUT" = "fails once" ] && [ "$(grep -c "rollout status daemonset/kindnet" "$CALLS")" = 1 ] && exit 1; exit 0;;'
               '  *"get deploy searxng"*) exit 1;; *"get secret metrics-key"*) printf "%s" "$CLUSTER_KEY" | base64;; *"get secret"*) exit 1;; *"get svc gateway -n envoy-gateway-system "*spec.type*) echo "$GATEWAY_TYPE";;'
               ' *port-forward*) [ "$FORWARD_STUB" = dies ] && exit 1; touch "$CALLS.port80"; [ "$FORWARD_STUB" = stays ] && exec /bin/sleep 5; exec /bin/sleep 1;;'
               ' *" logs -n envoy-gateway-system deploy/gateway -c envoy "*) [ -n "$OTHER_CLUSTER" ] || grep -o "probe=[^ ]*" "$CALLS";; "$FAIL") exit 1;; esac',
    "curl": 'case "$*" in *api.github.com*) echo \'{"tag_name": "v9.9.9"}\';;'
            ' *127.0.0.1:80/api/version*) [ -e "$CALLS.port80" ] && [ "$PORT_80" = webui ] && echo \'{"version": "9.9.9"}\';; */api/version*) echo \'{"version": "9.9.9"}\';;'
            ' */health*) echo \'{"daily": true, "memory": true}\';; *127.0.0.1:80) [ -e "$CALLS.port80" ];; esac',
    "sudo": 'while [ "${1#-}" != "$1" ]; do shift; done; case "$1" in sysctl|ifconfig|pkill) ;; *) exec "$@";; esac',
    "timeout": 'shift; exec "$@"', "ifconfig": "echo 10.254.254.254", "openssl": 'echo "${NEW_KEY:-secret}"', "sops": '[ -z "$SOPS_FAILS" ] && echo encrypted && cat | sed "s/key: .*/key: ENC/"',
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
        files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "scripts", "ops", "k8s", "charts", "argocd"],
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

    def script(self, name, *args, cwd=None, **extra):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "CALLS": str(self.calls), "CHECKOUT": str(self.repo),
               "KUBECONFIG": "/user/config", "HOME": str(self.root), "FAIL": "-", "FORWARD_STUB": "", "GATEWAY_TYPE": "NodePort", "PORT_80": "webui",
               "OTHER_CLUSTER": "", **extra}
        p = subprocess.run(["bash", str(self.repo / "scripts" / name), *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=60)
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

    def test_bootstrap_also_gives_the_network_enough_memory(self):
        def bootstrap(code=0, *args, **env):
            self.calls.write_text("")
            p, calls = self.script("../argocd/bootstrap.sh", "https://example.org/x.git", *args, **env)
            self.assertEqual(p.returncode, code, p.stderr)
            self.assert_only_target(calls, 0)
            return p, [c.split(" [KUBECONFIG")[0].split(" ", 5)[5] for c in calls]
        quick = "--request-timeout=15s -n kube-system "
        def change(old, new, index=0):
            at = f"/spec/template/spec/containers/{index}"
            return quick + "patch daemonset kindnet --type=json -p " + json.dumps([
                {"op": "test", "path": at + "/name", "value": "kindnet-cni"}, {"op": "test", "path": at + "/resources/limits", "value": old},
                {"op": "replace", "path": at + "/resources/limits", "value": new}], separators=(",", ":"))
        few, more = {"cpu": "100m", "memory": "50Mi"}, {"cpu": "500m", "memory": "200Mi"}
        limits, undo = change(few, more), change(more, few)
        wait = "-n kube-system rollout status daemonset/kindnet --timeout=60s"
        default, target = '{"cpu":"100m","memory":"50Mi"}', " ".join(TARGET) + " "
        apply = "--request-timeout=30s apply -f -"
        get, where, *rest = bootstrap(KINDNET=default)[1]
        self.assertIn("get daemonset kindnet", get)
        self.assertEqual(rest, [limits, get, wait, apply])
        mark = quick + "annotate daemonset kindnet local-ai-platform/raised-limits=failed --overwrite"
        self.assertIn(change(few, more, 1), bootstrap(KINDNET=default, KINDNET_WHERE="|sidecar kindnet-cni")[1])
        p, calls = bootstrap(KINDNET=default, KINDNET_WHERE="failed|kindnet-cni")          # not again with every call
        self.assertEqual((calls, "raised-limits-" in p.stderr), ([get, where, wait, apply], True))
        self.assertNotIn(apply, bootstrap(1, KINDNET=default, KINDNET_WHERE="failed|kindnet-cni", KINDNET_ROLLOUT="fails")[1])
        p, calls = bootstrap(KINDNET=default, KINDNET_WHERE="fails")          # perhaps it was marked
        self.assertEqual((calls, "kindnet" in p.stderr), ([get, where, apply], True))
        p, calls = bootstrap(KINDNET=default, KINDNET_ROLLOUT="fails once", KINDNET_BACK="1", FAIL=target + undo)      # back, but the answer got lost
        self.assertEqual(calls, [get, where, limits, get, wait, mark, undo, get, wait, apply])
        self.assert_only_target(self.calls.read_text().splitlines(), 5)
        for other in ("", '{"memory":"50Mi"}', '{"cpu":"2","memory":"50Mi"}', '{"cpu":"100m","memory":"200Mi"}'):   # another network, or on purpose
            self.assertEqual(bootstrap(KINDNET=other)[1], [get, apply])
        for env, calls_after, warns in (({"KINDNET_STAYS": "1"}, [], True), ({"KINDNET_STAYS": "1", "FAIL": target + limits}, [], True), ({"FAIL": target + limits}, [wait], False),      # refused; done, but the answer got lost
                                        ({"KINDNET_ROLLOUT": "fails once"}, [wait, mark, undo, wait], True)):
            with self.subTest(env):
                p, calls = bootstrap(KINDNET=default, **env)
                self.assertEqual((calls, "kindnet" in p.stderr), ([get, where, limits, get, *calls_after, apply], warns))
        for env in ({"KINDNET_ROLLOUT": "fails"}, {"KINDNET_ROLLOUT": "fails once", "FAIL": target + undo}):
            p, calls = bootstrap(1, KINDNET=default, **env)
            self.assertNotIn(apply, calls, "the network is down: change nothing else")
            self.assertIn(target.strip(), p.stderr)
        raised = json.dumps(more, separators=(",", ":"))
        self.assertEqual(bootstrap(KINDNET=raised)[1], [get, where, wait, apply])
        # broken without the mark, because that failed as well; not even readable: hands off
        self.assertEqual(bootstrap(KINDNET=raised, KINDNET_STAYS="1", KINDNET_ROLLOUT="fails once")[1], [get, where, wait, mark, undo, wait, apply])
        self.assertEqual(bootstrap(1, KINDNET=raised, KINDNET_WHERE="fails", KINDNET_ROLLOUT="fails")[1], [get, where, wait])
        stuck = {"KINDNET": raised, "KINDNET_WHERE": "failed|kindnet-cni", "KINDNET_STAYS": "1"}         # the way back failed the last time
        self.assertEqual(bootstrap(**stuck)[1], [get, where, undo, wait, apply])
        self.assertNotIn(apply, bootstrap(1, **stuck, KINDNET_ROLLOUT="fails")[1])
        self.assertNotIn(apply, bootstrap(1, **stuck, FAIL=target + undo)[1])
        printed, none = bootstrap(0, "--print")
        self.assertEqual(none, [])
        self.assertIn('- name: monitoring\n          value: "false"', printed.stdout)      # this cluster is not dev
        self.assertNotIn("@", printed.stdout.replace("git@", ""))

    def test_new_metrics_key(self):
        file, git = self.root / "Library/Application Support/ai-gateway/metrics-key", self.repo / "secrets/metrics-key.enc.yaml"
        git.parent.mkdir(exist_ok=True)
        git.write_text("# note\nbefore")
        one, two = "1" * 64, "2" * 64

        def run(code, *args, **env):
            p, calls = self.script("metrics-key.sh", *args, **env)
            self.assertEqual(p.returncode, code, p.stderr)
            self.assertNotIn(one, p.stdout + p.stderr + "".join(calls))
            self.assertEqual([f.name for f in file.parent.iterdir() if f != file], [], "nothing is left behind")
            return file.read_text().split() if file.exists() else []
        self.assertEqual(run(1), [])                                    # no usable key came out
        self.assertEqual(run(1, NEW_KEY=one, SOPS_FAILS="1"), [])
        self.assertEqual(git.read_text(), "# note\nbefore")
        self.assertEqual(run(0, NEW_KEY=one), [one])
        self.assertIn("# note", git.read_text())
        self.assertNotIn(one, git.read_text())
        self.assertEqual(file.stat().st_mode & 0o077, 0)
        self.assertEqual(run(1, NEW_KEY=two, SOPS_FAILS="1"), [one])
        self.assertEqual(run(0, NEW_KEY=two), [two, one], "the old one stays valid")
        self.assertEqual(run(1, NEW_KEY="3" * 64), [two, one], "one change at a time")
        self.assertEqual(run(1, "--drop-old", CLUSTER_KEY=one), [two, one])
        self.assertEqual(run(0, "--drop-old", CLUSTER_KEY=two), [two])
        self.assertEqual(run(1, "--drop-old", CLUSTER_KEY=two), [two])
        encrypted = git.read_text()
        git.parent.chmod(0o500)                                         # git cannot get it: nothing changes on the Mac either
        self.addCleanup(git.parent.chmod, 0o755)
        self.assertEqual(run(1, NEW_KEY=one), [two])
        git.parent.chmod(0o755)
        self.assertEqual((git.read_text(), [f.name for f in git.parent.iterdir()]), (encrypted, [git.name]))
        file.write_text(f"{one}\n{two}\n")                             # interrupted, or the change in git was thrown away
        self.assertEqual(run(1, "--undo", CLUSTER_KEY="3" * 64), [one, two])
        self.assertEqual(run(0, "--undo", CLUSTER_KEY=two), [two])
        lock = file.with_name("metrics-key.lock")
        lock.mkdir()                                                    # another call is at work
        for args in ((), ("--drop-old",), ("--undo",)):
            p, _ = self.script("metrics-key.sh", *args, NEW_KEY=one, CLUSTER_KEY=two)
            self.assertEqual((p.returncode, lock.is_dir(), file.read_text().split()), (1, True, [two]))
        self.assert_only_target(self.calls.read_text().splitlines(), 2)

    def test_ai_start(self):
        p, calls = self.script("ai-start.sh")
        self.assertIn("operational", p.stdout, p.stderr)
        self.assertIn("http://localhost:3999", p.stdout)
        self.assert_only_target(calls, 6)
        self.assertTrue([c for c in calls if " apply -f " in c and "searxng.yaml" in c])

    def test_start_screen_is_aligned_in_every_locale(self):
        show = '. scripts/ui.sh; banner v1; row warn Docker "not ready"; panel warn "Title (3 s)" "Down|memory, web search" "Browser|http://x/' + "y" * 70 + '"'
        for lang in ("C", "en_US.UTF-8", "de_DE.UTF-8"):
            p = subprocess.run(["/bin/bash", "-c", show], cwd=self.repo, env={**os.environ, "LC_ALL": lang}, capture_output=True)
            out = p.stdout.decode()                                    # bash 3.2 once cut special characters in half
            box = [line for line in out.splitlines() if line[2:3] in tuple("╭│├╰")]
            with self.subTest(lang):
                self.assertEqual((p.stderr, len(box), len({len(line) for line in box})), (b"", 6, 1), out)
                self.assertIn("  ! Docker               not ready\n", out)
                self.assertNotIn("\033", out)                          # no terminal, no colors

    def test_chat_local_also_with_sudo(self):
        p, calls = self.script("start.sh")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_only_target(calls, 4)
        forward = [c for c in calls if c.startswith("kubectl ") and "port-forward" in c]
        self.assertEqual(len(forward), 1)
        self.assertIn("[KUBECONFIG=/user/config]", forward[0])     # root would otherwise look into its own home
        self.assertTrue([c for c in calls if c.startswith("sudo env KUBECONFIG=/user/config kubectl")])

    def test_chat_local_stops_at_the_first_failure(self):
        for step, never in (("*scale*", " wait "), ("*wait*", "port-forward")):
            with self.subTest(step):
                self.calls.write_text("")
                body = STUBS["kubectl"].replace('"$FAIL")', f"{step})")
                (self.bin / "kubectl").write_text(STUB + body + "\n")
                p, calls = self.script("start.sh")
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn("Done", p.stdout)
                self.assertEqual([c for c in calls if never in c], [])

    def test_chat_local_reports_a_dead_forward(self):
        p, calls = self.script("start.sh", FORWARD_STUB="dies")
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("Done", p.stdout)
        self.assertTrue([c for c in calls if c.startswith("sudo kill -0 ")])      # it runs as root, a plain kill says "dead"

    def test_chat_local_ends_its_forward_as_root(self):
        p, calls = self.script("start.sh", GATEWAY_TYPE="NodePort", PORT_80="something else")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len([c for c in calls if re.match(r"sudo kill \d", c)]), 1)

    def test_chat_local_leaves_the_forward_of_another_checkout_alone(self):
        Path(f"{self.calls}.port80").touch()                       # somebody already serves port 80
        p, calls = self.script("start.sh")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Port 80", p.stderr)
        self.assertEqual([c for c in calls if c.startswith("kubectl ") and "port-forward" in c], [])
        pattern, before = (c.split(" -f ")[1].split(" [KUBECONFIG")[0] for c in calls if c.startswith("sudo pkill"))
        old = "kubectl --kubeconfig /cluster/kubeconfig --context kind-x port-forward svc/ingress-nginx-controller 80:80 -n ingress-nginx"
        self.assertRegex(old, before)                              # one left over from the time before the gateway
        self.assertNotRegex(old.replace("kind-x", "docker-desktop"), before)
        mine = "kubectl --kubeconfig /cluster/kubeconfig --context kind-x port-forward svc/gateway 80:80 -n envoy-gateway-system"
        self.assertRegex(mine, pattern)
        self.assertNotRegex(mine.replace("kind-x", "docker-desktop"), pattern)
        self.assertNotRegex(mine.replace("80:80", "8080:80"), pattern)

    def test_chat_local_where_docker_desktop_publishes_port_80(self):
        Path(f"{self.calls}.port80").touch()
        p, calls = self.script("start.sh", GATEWAY_TYPE="LoadBalancer")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("http://chat.local", p.stdout)
        self.assertEqual([c for c in calls if c.startswith("kubectl ") and "port-forward" in c], [])

    def test_chat_local_with_another_server_on_port_80(self):
        for kind in ("LoadBalancer", "NodePort"):                  # NodePort: our own forward, but Open WebUI does not answer
            with self.subTest(kind):
                (Path(f"{self.calls}.port80").touch if kind == "LoadBalancer" else Path(f"{self.calls}.port80").unlink)()
                p, _ = self.script("start.sh", GATEWAY_TYPE=kind, PORT_80="something else")
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn("Done", p.stdout)

    def test_chat_local_answered_by_the_open_webui_of_another_cluster(self):
        """Same version, same answer; only the access log of the own gateway tells them apart."""
        for kind in ("LoadBalancer", "NodePort"):
            with self.subTest(kind):
                (Path(f"{self.calls}.port80").touch if kind == "LoadBalancer" else Path(f"{self.calls}.port80").unlink)()
                p, _ = self.script("start.sh", GATEWAY_TYPE=kind, OTHER_CLUSTER="yes")
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn("Done", p.stdout)

    def test_second_ai_start_touches_nothing(self):
        (self.repo / "scripts/ai-qwen.sh").write_text("#!/bin/bash\necho models >> \"$CALLS\"\nexec /bin/sleep 20\n")
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "CALLS": str(self.calls), "HOME": str(self.root), "FAIL": "-"}
        first = subprocess.Popen(["bash", str(self.repo / "scripts/ai-start.sh")], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (first.kill(), first.wait(), first.stdout.close()))
        for line in first.stdout:
            if "operational" in line or "degraded" in line:
                break
        before = self.calls.read_text()
        self.assertIn("models", before)
        p, _ = self.script("ai-start.sh")
        self.assertEqual((p.returncode, self.calls.read_text()), (1, before))
        self.assertIn(f"PID {first.pid}", p.stderr)
        first.kill()
        first.wait()
        (self.repo / "scripts/ai-qwen.sh").write_text("#!/bin/bash\necho models >> \"$CALLS\"\n")
        self.assertIn("models", self.script("ai-start.sh")[1][len(before.splitlines()):])     # free again

    def test_relative_kubeconfig_starts_at_the_checkout(self):
        self.settings({"name": "x", "context": "kind-x", "kubeconfig": "terraform/kubeconfig", "webui_port": 3999})
        for cwd in (self.root, self.repo / "scripts"):
            self.calls.write_text("")
            _, calls = self.script("ai-start.sh", cwd=cwd)
            used = {c.split()[2] for c in calls if c.startswith("kubectl ")}
            self.assertEqual(used, {str(self.repo.resolve() / "terraform/kubeconfig")})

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
        self.patch(free_ports, "SERVICES", {n: (p, free_ports._server("mlx_lm.server", p, "org/model")) for n, p in self.ports.items()})

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    @staticmethod
    def free_port():
        with contextlib.closing(socket.create_server(("127.0.0.1", 0))) as s:
            return s.getsockname()[1]

    def server(self, name, program="mlx_lm.server", *extra, model="org/model"):
        path = self.dir / program
        path.write_text(SERVER)
        p = subprocess.Popen([sys.executable, str(path), "--model", model, "--port", str(self.ports[name]), *extra], stdout=subprocess.PIPE)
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

    def test_same_program_with_another_model_is_foreign(self):
        for model in ("other/model", "org/model-2", "x/org/model"):
            with self.subTest(model):
                p = self.server("daily", model=model)
                self.assertEqual(len(free_ports.free(["daily"])), 1)
                self.assertEqual((self.signals, p.poll()), ([], None))
                p.kill()
                p.wait()
                self.signals.clear()             # that was this test

    def test_unclear_owner_stops_everything(self):
        p = self.server("daily")
        broken = self.dir / "broken"
        broken.mkdir()
        for tool in ("lsof", "ps"):
            with self.subTest(tool):
                (broken / tool).write_text("#!/bin/sh\necho 'no permission' >&2\nexit 1\n")
                (broken / tool).chmod(0o755)
                self.patch(os, "environ", {**os.environ, "PATH": f"{broken}:{os.environ['PATH']}"})
                with self.assertRaises(free_ports.Unclear):
                    free_ports.free(["daily"])
                with self.assertRaises(SystemExit) as e:
                    free_ports.main(["daily"])
                self.assertIn("nothing started", str(e.exception))
                (broken / tool).unlink()
        self.patch(free_ports, "describe", lambda pid: None)      # listening, but ps does not know it
        self.assertIn("cannot be identified", free_ports.free(["daily"])[0])
        self.assertEqual((self.signals, p.poll()), ([], None))

    def test_watchdog_stops_only_our_daily(self):
        from gateway.watchdog import DailyWatchdog
        p = self.server("daily", model="other/model")
        with self.assertLogs("gateway.watchdog", "ERROR") as logs:
            DailyWatchdog(self.ports["daily"]).report_dead()
        self.assertEqual((self.signals, p.poll()), ([], None))
        self.assertIn("nichts beendet", logs.output[-1])
        p.kill()
        p.wait()
        self.signals.clear()                     # that was this test
        p = self.server("daily")
        with self.assertLogs("gateway.watchdog", "ERROR"):
            DailyWatchdog(self.ports["daily"]).report_dead()
        self.assertEqual(self.signals, [(p.pid, signal.SIGTERM)])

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


class TestSopsSetup(unittest.TestCase):
    """The key in the cluster is the only one that decrypts: it is replaced only by the very same key."""
    setUp, settings, script, git, with_remote = (getattr(TestClusterOfTheCheckout, n) for n in (
        "setUp", "settings", "script", "git", "with_remote"))

    def sops_setup(self, secret, data="", create="exit 0", keyring="exit 0"):
        """secret/data: shell code that answers the two questions about the secret; there is no local public key."""
        self.with_remote()
        self.calls.write_text("")
        for name, body in (("sops", ""), ("pbcopy", "cat >/dev/null"), ("pbpaste", ""), ("gpgconf", ""),
                           ("gpg", f'case "$*" in "--batch --list-keys") {keyring};; esac\n'
                                  'case "$*" in *--list-keys*) [ -n "$GNUPGHOME" ] && echo fpr:::::::::NEW;; *--import*|*--show-keys*) cat >/dev/null;; *--export-secret-keys*) echo key;; esac; exit 0'),
                           ("kubectl", f'case "$*" in *"get secret"*"-o name"*) {secret};; *"get secret"*) {data or "exit 0"};;'
                                       f' *"create -f -"*) {create};; esac')):
            (self.bin / name).write_text(STUB + body + "\n")
            (self.bin / name).chmod(0o755)
        p, calls = self.script("sops-setup.sh")
        return p, [c for c in calls if "create -f -" in c or "patch secret" in c or " apply " in c or "--import" in c or c.startswith("pbcopy")]

    def test_unclear_state_changes_nothing(self):
        for name, args in (("network", ("exit 1",)), ("unreadable", ("echo secret/sops-gpg", "exit 1")),
                           ("damaged", ("echo secret/sops-gpg", "echo '%%%'"))):
            with self.subTest(name):
                self.setUp()
                p, writes = self.sops_setup(*args)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(writes, [], p.stderr)

    def from_clipboard(self, present=True, cluster_key="", exec_="echo ok", write="keep", gpg="", paste=""):
        """→ (process, what was written in which way). write: shell code that decides about writing attempt $n;
        "keep" writes the secret, like a cluster that did it. gpg/paste: shell code that runs before every gpg / when the
        clipboard is read. The version of the secret is the checksum of its content and mark."""
        self.setUp()
        self.with_remote()
        self.calls.write_text("")
        stored = self.root / "stored"
        stored.touch()
        Path(f"{self.calls}.secret").write_text("old")          # what the cluster has
        Path(f"{self.calls}.mark").touch()
        for name, body in (
                ("sops", ""), ("pbcopy", "cat >/dev/null"),
                ("pbpaste", paste + '\nif [ -e "$CALLS.read" ]; then echo swapped; else touch "$CALLS.read"; echo "BEGIN PGP PRIVATE KEY BLOCK good"; fi'),
                ("gpg", gpg + '\ncase "$*" in *--list-keys*) echo fpr:::::::::GOOD;; *--export*) echo good;; *--show-keys*) k=$(cat); case "$k" in *good*) echo fpr:::::::::GOOD;;'
                        f' old) [ -z "{cluster_key}" ] || echo fpr:::::::::{cluster_key};; esac;; esac; exit 0'),
                ("kubectl", 'v() { cat "$CALLS.secret" "$CALLS.mark" | cksum | tr " " -; }; field() { printf %s "$b" | sed -n "s|.*\\"$1\\":\\"\\([^\\"]*\\)\\".*|\\1|p"; }\n'
                            f'case "$*" in *"-o name"*) {"echo secret/sops-gpg" if present else "exit 0"};; *" exec "*) {exec_};;'
                            ' *"get secret"*) printf "{\\"metadata\\":{\\"resourceVersion\\":\\"%s\\",\\"annotations\\":{\\"local-ai-platform/written-by\\":\\"%s\\"}},\\"data\\":{\\"private.asc\\":\\"%s\\"}}" "$(v)" "$(cat "$CALLS.mark")" "$(base64 < "$CALLS.secret" | tr -d "\\n")";;'
                            ' *"patch secret"*|*"create -f -"*) b=$(cat); echo x >> "$CALLS.n"; n=$(grep -c x "$CALLS.n"); h=create; case "$*" in *patch*) h=patch;; esac;'
                            f' [ $h = create ] || [ "$(field resourceVersion)" = "$(v)" ] || {{ echo "$h conflict" >> {stored}; exit 1; }};'
                            f' echo "$h $(field private.asc | base64 -d)" >> {stored}; keep() {{ field private.asc | base64 -d > "$CALLS.secret"; field local-ai-platform/written-by > "$CALLS.mark"; }}; {write};; esac')):
            (self.bin / name).write_text(STUB + body + "\n")
            (self.bin / name).chmod(0o755)
        p, _ = self.script("sops-setup.sh")
        return p, stored.read_text().splitlines()

    def test_key_from_the_clipboard(self):
        """What is checked is what gets stored, and a key that does not decrypt gives way to the one before."""
        new, old = "BEGIN PGP PRIVATE KEY BLOCK good", "old"
        for args, ok, written, said in (
                ({}, True, [f"patch {new}"], ""),
                ({"present": False}, True, [f"create {new}"], ""),                       # never over one that appeared meanwhile
                ({"exec_": "exit 1"}, False, [f"patch {new}", f"patch {old}"], "ist zurück"),
                ({"write": "exit 1"}, False, [f"patch {new}"], "unverändert"),
                ({"write": "keep; exit $((n == 1))"}, False, [f"patch {new}", f"patch {old}"], "ist zurück"),      # written, answer lost
                ({"write": 'printf repaired > "$CALLS.secret"; exit 1'}, False, [f"patch {new}"], "jemand anderes"),
                ({"exec_": "exit 1", "write": "[ $n = 2 ] || keep"}, False, [f"patch {new}", f"patch {old}"], "NICHT zurückspielen"),
                ({"exec_": "exit 1", "write": "[ $n = 2 ] && exit 1; keep"}, False, [f"patch {new}", f"patch {old}"], "NICHT zurückspielen"),
                ({"paste": 'printf repaired > "$CALLS.secret"'}, False, ["patch conflict"], "jemand anderes"),          # since it was read
                ({"paste": 'echo "BEGIN PGP PRIVATE KEY BLOCK good" > "$CALLS.secret"; echo other > "$CALLS.mark"'}, False, ["patch conflict"], "jemand anderes"),   # same key, other run
                ({"write": 'keep; printf repaired > "$CALLS.secret"', "exec_": "exit 1"}, False, [f"patch {new}"], "jemand anderes"),   # by hand, our mark stays
                ({"paste": 'printf "a|b" > "$CALLS.mark"'}, False, ["patch conflict"], "unverändert"),
                ({"gpg": 'case "$*" in *--show-keys*) exit 2;; esac', "cluster_key": "OTHER"}, False, [], "nicht prüfbar"),   # not "damaged"
                ({"cluster_key": "OTHER"}, False, [], "anderer gültiger Schlüssel")):
            with self.subTest(args):
                p, stored = self.from_clipboard(**args)
                self.assertEqual((p.returncode == 0, stored), (ok, written), p.stderr)
                self.assertIn(said, p.stderr)
                self.assertNotIn("private.asc\":", self.calls.read_text())        # never an argument: every user can see those

    def test_first_setup_creates_and_never_replaces(self):
        p, writes = self.sops_setup("exit 0")
        self.assertTrue([w for w in writes if "create -f -" in w], p.stderr)
        self.assertTrue([w for w in writes if "--import" in w])
        made = [c for c in self.calls.read_text().splitlines() if "--quick-" in c]
        self.assertEqual([next(w for w in c.split() if "25519" in w) for c in made], ["ed25519", "cv25519"])    # short enough for any notes field
        self.setUp()
        p, writes = self.sops_setup("exit 0", keyring="exit 2")        # gpg cannot say whether there is a key
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(writes, [], p.stderr)
        self.assertIn("Schlüsselbund", p.stderr)
        self.setUp()
        p, writes = self.sops_setup("exit 0", create="exit 1")         # somebody else was faster
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len(writes), 1, writes)


class TestCopyRunbook(unittest.TestCase):
    """The script in docs/runbooks/copy-pvc-data.md: only into an empty destination, DONE only for a complete, intact copy."""
    def copy(self, damaged=False, present=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old, new = Path(tmp.name) / "old", Path(tmp.name) / "new"
        (old / "sub").mkdir(parents=True)
        new.mkdir()
        for name in ("webui.db", "sub/a\nb.sqlite3"):
            with contextlib.closing(sqlite3.connect(old / name)) as c:
                c.execute("create table t(x)")
                c.commit()
        for name in ("..hidden", ".env", "sub/x y"):
            (old / name).write_text(name)
        (old / "link.db").symlink_to(Path(tmp.name) / "nowhere.db")
        if damaged:
            (old / "sub/a\nb.sqlite3").write_bytes(b"damaged" * 1000)
        for name in present:
            (new / name).mkdir() if name.endswith("/") else (new / name).write_text("present")
        text = (REPO / "docs/runbooks/copy-pvc-data.md").read_text()
        block = text[text.index("        - |\n") + len("        - |\n"):text.index("      volumeMounts:")]
        script = "\n".join(line[10:] for line in block.splitlines()).replace("/old/", f"{old}/").replace("/new", str(new))
        p = subprocess.run(["sh", "-ec", script], capture_output=True, text=True, timeout=30)
        self.assertEqual("DONE" in p.stdout, p.returncode == 0, p.stderr)
        self.assertFalse((Path(tmp.name) / "nowhere.db").exists())
        names = lambda folder: {str(f.relative_to(folder)): os.readlink(f) if f.is_symlink() else f.read_bytes() if f.is_file() else None  # noqa: E731
                                for f in folder.rglob("*")}
        return p.returncode == 0, names(old), names(new)

    def test_complete_copy(self):
        done, old, new = self.copy()
        self.assertTrue(done)
        self.assertEqual((len(old), new), (7, old))
        self.assertTrue(self.copy(present=["lost+found/"])[0])

    def test_destination_in_use_is_not_touched(self):
        for name in ("webui.db", "..x", ".env", "lost+found"):
            done, _, new = self.copy(present=[name])
            self.assertEqual((done, new), (False, {name: b"present"}))

    def test_damaged_database_is_not_done(self):
        self.assertFalse(self.copy(damaged=True)[0])


class TestOneStarter(unittest.TestCase):
    """ai-qwen.sh twice: the second one must neither stop nor start anything."""
    def test_second_start_gives_way(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            scripts, calls = root / "scripts", root / "calls"
            (scripts / "gateway").mkdir(parents=True)
            shutil.copy2(REPO / "scripts/ai-qwen.sh", scripts)
            shutil.copy2(REPO / "scripts/start_lock.sh", scripts)
            shutil.copy2(REPO / "scripts/ui.sh", scripts)
            log = f"import sys\nopen({str(calls)!r}, 'a').write(sys.argv[0].rsplit('/', 1)[1] + '\\n')\n"
            (scripts / "free_ports.py").write_text(log)
            (scripts / "ai_gateway.py").write_text(log + "import time\ntime.sleep(30)\n")
            (scripts / "gateway/config.py").write_text("print('/bin/sleep 30 x')\n".replace(" x", ""))
            env = {**os.environ, "HOME": str(root)}
            cmd = ["bash", str(scripts / "ai-qwen.sh")]

            def start():
                p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
                self.addCleanup(lambda: (p.poll() is None and os.killpg(p.pid, signal.SIGKILL), p.wait(), p.stdout.close()))
                for line in p.stdout:
                    if "this window" in line or "already running" in line:
                        return p, line
                self.fail("ended without a message")
            first, _ = start()
            second, message = start()
            self.assertIn(f"PID {first.pid}", message)
            self.assertEqual((second.wait(10), first.poll(), calls.read_text().count("free_ports.py")), (1, None, 1))
            first.terminate()
            first.wait(10)
            third, message = start()                               # free again, whatever happened to the first one
            self.assertIn("this window", message)
            third.kill()                                           # even SIGKILL leaves no lock behind: its servers do not hold it
            third.wait(10)
            self.assertIn("this window", start()[1])


if __name__ == "__main__":
    unittest.main(verbosity=1)
