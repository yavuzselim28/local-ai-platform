"""The parts of a running gateway and how they are put together from the settings."""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field

from . import config
from .auth import KeyRing
from .coder import OnDemandModel, make_rivals
from .memory import BlockStore, MemoryClient
from .metrics import Metrics
from .priority import PrefillGate
from .stats import Activity, StatsWriter
from .upstream import is_up, target_up
from .watchdog import DailyWatchdog


@dataclass
class App:
    stats: StatsWriter
    coder: OnDemandModel | None = None
    vision: OnDemandModel | None = None
    memory: MemoryClient | None = None
    started: float = field(default_factory=time.time)
    gate: PrefillGate = field(default_factory=PrefillGate)   # chats take priority over background tasks
    watchdog: DailyWatchdog | None = None                   # restarts a hung Daily (production only)
    keys: KeyRing = field(default_factory=KeyRing)          # no keys = no key needed (config.key_ring)
    activity: Activity = field(default_factory=Activity)
    metrics: Metrics = field(default_factory=Metrics)       # GET /metrics
    metrics_keys: KeyRing = field(default_factory=KeyRing)  # who may read it (no key = nobody)

    def manager(self, target: str) -> OnDemandModel | None:
        return {"coder": self.coder, "vision": self.vision}.get(target)


class Hold:
    """The on-demand model a request uses stays loaded until release()."""

    def __init__(self, app: App, target: str):
        self.app, self.model = app, app.manager(target)
        if self.model:
            self.model.begin()      # BEFORE ensure_up: otherwise the idle watchdog could unload the model in between

    def switch(self, target: str) -> bool:
        """Hold the model of another target instead; False if that one is being unloaded right now."""
        self.release()
        model = self.app.manager(target)
        if model and not model.join():
            return False
        self.model = model
        return True

    def release(self) -> None:
        model, self.model = self.model, None
        if model:
            model.end()


def start_server(target: config.ModelConfig, log_file: str, env: dict | None = None) -> subprocess.Popen:
    with open(log_file, "a") as log:      # the process keeps its own copy
        return subprocess.Popen(config.server_cmd(target), stdout=log, stderr=subprocess.STDOUT, start_new_session=True, env=env)


def build_app() -> App:
    metrics = Metrics()
    stats = StatsWriter(config.STATS_FILE, config.STATS_MAX_BYTES, metrics.observe)
    app = App(stats=stats, metrics=metrics, memory=MemoryClient(config.MEMORY_URL, blocks=BlockStore(config.MEMORY_BLOCKS_FILE))
                                    if config.memory_enabled() else None,
              watchdog=DailyWatchdog(config.DAILY.port), keys=config.key_ring(),
              metrics_keys=config.metrics_key_ring())
    if config.coder_on_demand():
        def start_coder():
            return start_server(config.CODER, config.CODER_LOG)
        app.coder = OnDemandModel(start_process=start_coder, is_up=lambda: is_up(config.CODER.port),
                                 idle_seconds=config.coder_idle_minutes() * 60, on_event=stats.write,
                                 rival_wait=config.rival_wait_s())
        app.coder.start_watchdog()
    if config.vision_on_demand():
        def start_vision():
            # the model is in the HF cache; never download silently
            return start_server(config.VISION, config.VISION_LOG, {**os.environ, "HF_HUB_OFFLINE": "1"})
        app.vision = OnDemandModel(start_process=start_vision, is_up=lambda: target_up("vision"),
                                   idle_seconds=config.vision_idle_minutes() * 60, on_event=stats.write,
                                   start_timeout=180, label="Vision", event="vision", rival_wait=config.rival_wait_s())
        app.vision.start_watchdog()
    if app.coder and app.vision and config.one_on_demand():
        make_rivals(app.coder, app.vision)
    return app
