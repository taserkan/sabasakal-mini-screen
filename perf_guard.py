"""Game-time housekeeping: background priority and a stutter report.

While a game runs (cs2.exe by default):

* chosen background apps (git, editors, chat apps, sync clients) run at
  "below normal" priority, so a burst of theirs cannot take CPU time the
  game needs; each process gets its own priority back when the game exits
  (or when the app quits);
* CPU bursts of other processes and RAM pressure are noted, and a short
  report is shown in the control panel when the game closes;
* Codex's computer-use helper is closed, because it hides the game's cursor.

Nothing else is ever killed, suspended or raised in priority.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable  # noqa: F401

import psutil

SAMPLE_SECONDS = 3.0
RAM_PRESSURE_PERCENT = 90.0
# A process using this share of the whole CPU (all cores) in one sample is a burst.
SPIKE_PERCENT = 15.0
DEFAULT_BACKGROUND = (
    "git.exe", "code.exe", "bun.exe", "chatgpt.exe", "slack.exe", "onedrive.exe",
    "discord.exe", "codex.exe",
)
# Codex's computer-use helper keeps the cursor after a task ends: the cursor is
# missing in CS2's menus until it exits. Codex starts it again on its next task.
CURSOR_HOLDERS = ("codex-computer-use.exe",)
IGNORED = {"system idle process", "system", "idle", "memory compression", "registry"}


@dataclass
class Spike:
    at: dt.datetime
    name: str
    percent: float


@dataclass
class GameReport:
    started: dt.datetime
    spikes: list[Spike] = field(default_factory=list)
    ram_peak: float = 0.0

    def summary(self) -> str:
        parts = []
        if self.spikes:
            worst = max(self.spikes, key=lambda s: s.percent)
            parts.append(f"{len(self.spikes)} yük sıçraması · en büyüğü {worst.name.removesuffix('.exe')} "
                         f"%{round(worst.percent)} ({worst.at:%H:%M})")
        if self.ram_peak >= RAM_PRESSURE_PERCENT:
            parts.append(f"RAM %{round(self.ram_peak)}'e çıktı")
        return "Oyun raporu: " + (" · ".join(parts) if parts else "temiz, sıçrama yok")


class PerfGuard:
    def __init__(
        self,
        game_running: Callable[[], bool],
        settings: Callable[[], dict],
        notify: Callable[[str], None],
        log: Callable[[str], None] | None = None,
        processes: Callable[[], Iterable] = lambda: psutil.process_iter(["name", "cpu_times"]),
        ram_percent: Callable[[], float] = lambda: psutil.virtual_memory().percent,
        cpu_count: int = psutil.cpu_count() or 1,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = dt.datetime.now,
        services=None,
    ) -> None:
        self._services = services  # game_mode.ServicePauser (optional)
        self._game_running = game_running
        self._settings = settings
        self._notify = notify
        self._log = log or (lambda _m: None)
        self._processes = processes
        self._ram_percent = ram_percent
        self._cpu_count = cpu_count
        self._clock = clock
        self._now = now
        self._in_game = False
        self._report: GameReport | None = None
        self._cpu: dict[int, tuple[str, float]] = {}
        self._cpu_at: float | None = None
        self._lowered: dict[int, tuple[object, int]] = {}  # pid -> (process, original priority)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _background(self) -> set[str]:
        names = self._settings().get("perf_background_apps") or DEFAULT_BACKGROUND
        return {str(name).lower() for name in names}

    # ---- one sample ------------------------------------------------------------
    def tick(self) -> None:
        running = bool(self._game_running())
        if self._services is not None:
            try:
                self._services.tick(running)
            except Exception as exc:
                self._log(f"perf: game mode failed: {type(exc).__name__}: {exc}")
        if running and not self._in_game:
            self._start()
        elif not running and self._in_game:
            self._finish()
            return
        if not running:
            return
        lower = bool(self._settings().get("perf_lower_background", True))
        background = self._background() if lower else set()
        free_cursor = bool(self._settings().get("perf_free_cursor", True))
        now, sample = self._clock(), {}
        for process in self._processes():
            try:
                name = (process.info["name"] or "").lower()
                times = process.info["cpu_times"]
                if free_cursor and name in CURSOR_HOLDERS:
                    process.kill()
                    self._log(f"perf: {name} closed, it was holding the mouse cursor")
                    continue
                if not name or times is None:
                    continue
                sample[process.pid] = (name, times.user + times.system)
                if name in background and process.pid not in self._lowered:
                    self._lower(process)
            except (psutil.Error, AttributeError, TypeError, KeyError):
                continue
        if self._cpu_at is not None and self._report is not None:
            elapsed = max(0.5, now - self._cpu_at)
            per_app: dict[str, float] = {}
            for pid, (name, total) in sample.items():
                before = self._cpu.get(pid)
                if before is None or before[0] != name or name in IGNORED or name == "cs2.exe":
                    continue
                share = (total - before[1]) / elapsed / self._cpu_count * 100.0
                per_app[name] = per_app.get(name, 0.0) + max(0.0, share)
            for name, share in per_app.items():
                if share >= SPIKE_PERCENT:
                    self._report.spikes.append(Spike(self._now(), name, share))
                    self._log(f"perf: {name} used {share:.0f}% of the CPU during the game")
            self._report.ram_peak = max(self._report.ram_peak, float(self._ram_percent()))
        self._cpu, self._cpu_at = sample, now

    def _start(self) -> None:
        self._in_game = True
        self._report = GameReport(self._now())
        self._cpu, self._cpu_at = {}, None

    def _finish(self) -> None:
        self._in_game = False
        self.restore()
        report, self._report = self._report, None
        if report is not None and self._settings().get("perf_game_report", True):
            text = report.summary()
            self._notify(text)
            self._log(f"perf: {text}")

    # ---- priorities --------------------------------------------------------------
    def _lower(self, process) -> None:
        try:
            original = process.nice()
            if original in (psutil.IDLE_PRIORITY_CLASS, psutil.BELOW_NORMAL_PRIORITY_CLASS):
                return  # already low: leave it as it is
            process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            self._lowered[process.pid] = (process, original)
        except (psutil.Error, OSError):
            pass

    def restore(self) -> None:
        """Every lowered process that still runs gets its own priority back."""
        lowered, self._lowered = self._lowered, {}
        for process, original in lowered.values():
            try:
                if process.is_running():
                    process.nice(original)
            except (psutil.Error, OSError):
                pass

    # ---- thread --------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        if self._services is not None:
            self._services.restore()  # leftovers of a crash during a game
        self._thread = threading.Thread(target=self._run, name="perf-guard", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None
        self.restore()
        if self._services is not None:
            self._services.restore()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                self._log(f"perf: tick failed: {type(exc).__name__}: {exc}")
            self._stop.wait(SAMPLE_SECONDS)
