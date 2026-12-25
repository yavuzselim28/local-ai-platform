"""Security scan: known vulnerabilities in what runs here, found by grype (brew install grype).

Hundreds of findings per image are normal, most of them never matter. A warning is only worth it if a vulnerability is known
to be exploited (CISA KEV) or likely to be (EPSS). What was looked at and does not apply here is written with its reason and
the exact package version into ops/grype/NAME.yaml, only for that image or program: with the next version of the package it
is reported again.
"""
from __future__ import annotations

import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

from agents.patch_base import Component
from i18n import tr
from lib import ENV, ENVIRONMENT, INFO, OK, PIPX_VENVS, REPO_DIR, WARN, load_state, run, save_state

EVERY = 6.5 * 86400
LIKELY = 0.1                    # EPSS: probability of being exploited within 30 days
SYSTEM = {"kube-system", "local-path-storage"}      # part of Docker Desktop and kind, updated with them
SCAN_S, SHOWN = 600, 5
CONFIGS = REPO_DIR / "ops/grype"
# only for exactly what was looked at, not for another image with the same last name
EXCEPTIONS = {"ghcr.io/open-webui/open-webui": "open-webui.yaml", f"dir:{PIPX_VENVS / 'mempalace'}": "mempalace.yaml"}


def images() -> tuple[dict[str, str], list[str]]:
    """What runs in the cluster: {reference with digest: short name}, and the containers that cannot be told exactly."""
    rc, out = run(["kubectl", "get", "pods", "-A", "-o", "json"], timeout=30, stderr=False)
    if rc != 0:
        raise OSError(tr("Kubernetes does not answer"))
    found, unknown = {}, []
    for pod in json.loads(out)["items"]:
        if pod["metadata"]["namespace"] in SYSTEM or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
            continue
        for kind in ("containers", "initContainers", "ephemeralContainers"):
            status = {c["name"]: c.get("imageID", "") for c in pod.get("status", {}).get(kind[:-1] + "Statuses") or []}
            for c in pod["spec"].get(kind) or []:
                ref = status.get(c["name"], "").removeprefix("docker-pullable://")
                if "@sha256:" in ref:
                    found[ref] = ref.split("@")[0].removeprefix("registry.k8s.io/").split("/", 1)[-1]
                else:
                    unknown.append(f"{pod['metadata']['name']}/{c['name']}")
    if not found:
        raise ValueError(tr("no images found"))
    return found, unknown


def programs() -> dict[str, str]:
    if not ENVIRONMENT.host:
        return {}
    return {f"dir:{p}": p.name for name in ("mlx-lm", "mlx-vlm", "mempalace") if (p := PIPX_VENVS / name).is_dir()}


def scan(source: str) -> dict:
    """{"urgent": {id: text}, "total": number of critical and high ones}; ValueError without a result."""
    configs = ["base.yaml", *([EXCEPTIONS[known]] if (known := source.split("@")[0]) in EXCEPTIONS else [])]
    rc, out = run(["grype", source, "-q", "-o", "json", *(x for c in configs for x in ("-c", str(CONFIGS / c)))], timeout=SCAN_S, stderr=False)
    try:
        matches = json.loads(out)["matches"] if rc == 0 else None
    except (ValueError, KeyError):
        matches = None
    if matches is None:
        raise ValueError(tr("grype gave no result"))
    urgent, total = {}, set()
    for m in matches:
        v, package = m["vulnerability"], m["artifact"]
        same = [v, *m.get("relatedVulnerabilities", [])]
        cve = next((x["id"] for x in same if x["id"].startswith("CVE-")), v["id"])
        if v["severity"] in ("Critical", "High"):
            total.add(cve)
        exploited = any(x.get("knownExploited") for x in same)
        likely = max((e.get("epss", 0) for x in same for e in x.get("epss") or []), default=0)
        if exploited or likely >= LIKELY and v["severity"] != "Negligible":        # rated by the distribution of the package
            fixed = (v.get("fix") or {}).get("versions") or []
            urgent[cve] = (f"{cve} {package['name']} {package['version']} ("
                            + (tr("is being exploited") if exploited else tr("{n} % likely to be exploited", n=round(likely * 100)))
                            + ", " + (tr("fixed in {version}", version=fixed[0]) if fixed else tr("no fix")) + ")")
    return {"urgent": urgent, "total": len(total)}


class Scan(Component):
    def update(self) -> None:
        """The part of the daily run."""
        if not shutil.which("grype", path=ENV["PATH"]) or time.time() - load_state("scan").get("time", 0) < EVERY:
            return
        self.act(tr("look for known vulnerabilities (grype)"))
        if not self.dry_run and self.check():
            save_state("scan", {"time": time.time()})

    def check(self) -> bool:
        """True if everything was scanned."""
        if not shutil.which("grype", path=ENV["PATH"]):
            self.r.add(tr("Security"), "grype", WARN, tr("not installed (brew install grype)"))
            return False
        complete = True
        if run(["grype", "db", "update", "-q"], timeout=300)[0] != 0:   # without network an older list is still useful
            complete = False
            self.r.add(tr("Security"), "grype", INFO, tr("the list of vulnerabilities could not be updated, an older one is used"))
        sources = programs()
        try:
            found, unknown = images()
            sources |= found
            if unknown:
                complete = False
                self.r.add(tr("Security"), "Images", WARN, tr("not scanned: {error}", error=", ".join(unknown)))
        except (OSError, ValueError) as e:
            complete = False
            self.r.add(tr("Security"), "Images", WARN, tr("not scanned: {error}", error=e))

        def one(source):
            try:
                return scan(source)
            except (OSError, ValueError, KeyError, TypeError) as e:
                return e
        with ThreadPoolExecutor(3) as pool:
            for name, result in zip(sources.values(), pool.map(one, sources), strict=True):
                if isinstance(result, Exception):
                    complete = False
                    self.r.add(tr("Security"), name, WARN, tr("not scanned: {error}", error=result))
                    continue
                urgent = list(result["urgent"].values())
                more = tr(" and {n} more", n=len(urgent) - SHOWN) if len(urgent) > SHOWN else ""
                self.r.add(tr("Security"), name, WARN if urgent else OK,
                           ("; ".join(urgent[:SHOWN]) + more if urgent else tr("nothing that is exploited or likely to be"))
                           + tr(" · critical or high in total: {n}", n=result["total"]))
        return complete
