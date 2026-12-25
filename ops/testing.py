"""Imported first by the tests of the ops agents: nothing of this computer may get in, nothing of the tests out."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for _name in [n for n in os.environ if n.startswith("GIT_")]:   # set in git hooks: would point the throwaway repos at this one
    del os.environ[_name]
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")   # no hooks or signing of the user
os.environ["AI_LANG"] = "de"   # whatever the user saved; this way the translations are checked as well
import socket                                # noqa: E402
socket.getfqdn = lambda name="": name or "localhost"      # every test server asks; on GitHub each lookup takes seconds
import lib                                   # noqa: E402

# never write state (change log, approvals, scout cache) to the real ops/state
_STATE_TMP = tempfile.TemporaryDirectory()
lib.STATE_DIR = Path(_STATE_TMP.name)
lib.PIPX_VENVS = lib.STATE_DIR / "no-pipx"          # nor touch the installed programs
lib.BACKUP_DIR = lib.STATE_DIR / "backups"          # nor the backups
real_run = lib.run          # for the tests of run() itself


def _guarded(cmd, *args, **kwargs):
    """Nor reach the clusters and services of this Mac: a test has to replace run() for these."""
    if os.path.basename(cmd[0]) in ("kubectl", "docker", "grype", "launchctl", "pipx", "brew", "helm"):
        raise AssertionError(f"a test would really start: {' '.join(map(str, cmd))[:200]}")
    return real_run(cmd, *args, **kwargs)


lib.run = _guarded
from agents import quality                   # noqa: E402
quality.STORE = lib.STATE_DIR / "quality"           # nor see the reviews of this Mac
