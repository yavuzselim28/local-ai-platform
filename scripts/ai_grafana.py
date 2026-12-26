#!/usr/bin/env python3
"""ai grafana — opens the dashboards of the monitoring (docs/monitoring.md).

Grafana is not reachable from outside the cluster. This connects it with this Mac for as long as it runs (Ctrl-C ends it),
on 127.0.0.1 only: http://127.0.0.1:3002 in dev, 3003 for a cluster whose Open WebUI is on 3001.
"""
from __future__ import annotations

import argparse
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from i18n import _  # noqa: E402
from settings import ENVIRONMENT  # noqa: E402

PORT = ENVIRONMENT.grafana_port
URL = f"http://127.0.0.1:{PORT}/"
START_S = 20


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai grafana", description=_("open the monitoring (Prometheus and Grafana) in the browser"))
    p.add_argument("--no-open", action="store_true", help=_("skip opening the browser"))
    return p


def forward() -> list[str]:
    return ["kubectl", *ENVIRONMENT.kubectl, "-n", "monitoring", "port-forward", "--address", "127.0.0.1", "svc/grafana", f"{PORT}:3000"]


def taken() -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def connected(said) -> bool:
    """kubectl says so once it has the port."""
    said.seek(0)
    return "Forwarding from" in said.read(1000)


def answers() -> bool:
    try:
        with urllib.request.urlopen(URL + "api/health", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not ENVIRONMENT.monitored:
        print(_("The monitoring is switched off for “{name}” (\"monitoring\" in environment.json, docs/monitoring.md)").format(
            name=ENVIRONMENT.name), file=sys.stderr)
        return 1
    if taken():         # maybe an ai grafana in another tab, maybe something else: do not send the browser there
        print(_("Port {port} is already in use. Is ai grafana running in another tab?").format(port=PORT), file=sys.stderr)
        return 1
    process, ended = None, []

    def end(*_args) -> None:
        ended.append(True)
        if process:                 # while kubectl starts nobody could end it: a moment later
            raise KeyboardInterrupt
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):      # however it is ended, the connection must not stay open
        signal.signal(sig, end)
    try:
        said = tempfile.TemporaryFile("w+")  # noqa: SIM115  (closed below)
        try:
            process = subprocess.Popen(forward(), stdout=said)
        except FileNotFoundError:
            print(_("kubectl is missing"), file=sys.stderr)
            return 1
        if ended:
            return 0
        until = time.monotonic() + START_S
        while not (connected(said) and answers()):       # only then it is Grafana and not another program that was faster
            if process.poll() is not None or time.monotonic() > until:
                print(_("Grafana does not answer. See: kubectl {args} -n monitoring get pods").format(
                    args=" ".join(ENVIRONMENT.kubectl)), file=sys.stderr)
                return 1
            time.sleep(0.3)
        print(_("Grafana: {url} · Ctrl-C ends the connection").format(url=URL), flush=True)
        if not args.no_open:
            webbrowser.open(URL)
        process.wait()
        print(_("The connection to Grafana ended. Start ai grafana again."), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):      # a second one must not interrupt this
            signal.signal(sig, signal.SIG_IGN)
        said.close()
        if process:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    sys.exit(main())
